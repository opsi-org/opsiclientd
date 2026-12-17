# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
test_control_pipe
"""

from __future__ import annotations

import os
import shutil
import threading
import time
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import MagicMock, PropertyMock, patch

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
from opsiclientd.EventProcessing import EventProcessingThread
from opsiclientd.nonfree.CacheService import (
	CacheService,
	ProductCacheException,
	ProductCacheInsufficientCacheSpaceException,
	ProductCacheService,
)
from opsiclientd.nonfree.DepotSync import DepotToLocalDirectorySynchronizer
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


@pytest.fixture
def smart_product_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[ProductCacheService]:
	monkeypatch.setitem(State()._state, "smart_cache_active", True)

	def update_config(cache: ProductCacheService) -> None:
		cache._storage_dir = tmp_path
		cache._temp_dir = tmp_path / "tmp"
		cache._product_cache_dir = tmp_path / "depot"
		cache._product_cache_target_size = 0
		cache._product_cache_max_size = 1_000_000
		cache._min_free_disk_space = 0

	with (
		patch.object(ProductCacheService, "_updateConfig", update_config),
		patch("opsiclientd.nonfree.CacheService.state") as cache_state,
	):
		cache_state.get.side_effect = lambda name, default=None: State().get(name, default) if name == "smart_cache_active" else {}
		cache = ProductCacheService(opsiclientd=None)  # ty: ignore[invalid-argument-type]
		yield cache


def add_cached_login_test_product(cache: ProductCacheService, product_id: str, script: str | None, mtime: int) -> Product:
	product = LocalbootProduct(id=product_id, productVersion="1", packageVersion="1", userLoginScript=script)
	product_dir = cache._product_cache_dir / product_id
	product_dir.mkdir()
	(product_dir / (script or "setup.ins")).write_text("content", encoding="utf-8")
	(product_dir / "payload.bin").write_text("payload", encoding="utf-8")
	manifest = create_package_content_file(product_dir)
	os.utime(manifest, (mtime, mtime))
	cache._state["cached_products"][product_id] = {
		"productVersion": product.productVersion,
		"packageVersion": product.packageVersion,
		"userLoginScript": script,
		"completed": 1,
	}
	cache.update_cache_dir_sizes(force=True)
	return product


def test_smart_cache_retention_priority_and_hard_limit(smart_product_cache: ProductCacheService) -> None:
	cache = smart_product_cache
	add_cached_login_test_product(cache, "login", "login.ins", 1)
	add_cached_login_test_product(cache, "ordinary", None, 2)
	add_cached_login_test_product(cache, "needed--variant", None, 3)
	cache._product_cache_target_size = cache.get_cache_dir_size("login") + cache.get_cache_dir_size("needed--variant")
	cache.trimProductCache(needed_products=["needed"])
	assert {p.name for p in cache._product_cache_dir.iterdir()} == {"needed--variant", "login"}

	add_cached_login_test_product(cache, "ordinary", "", 2)
	ordinary_size = cache.get_cache_dir_size("ordinary")
	cache._freeProductCacheSpace(ordinary_size, needed_products=["needed"])
	assert not (cache._product_cache_dir / "ordinary").exists()
	assert (cache._product_cache_dir / "login").exists()
	cache._freeProductCacheSpace(cache.get_cache_dir_size("login"), needed_products=["needed"])
	assert not (cache._product_cache_dir / "login").exists()
	with pytest.raises(ProductCacheInsufficientCacheSpaceException):
		cache._freeProductCacheSpace(1, needed_products=["needed"])


def test_smart_cache_preserves_oldest_first_within_priority(smart_product_cache: ProductCacheService) -> None:
	cache = smart_product_cache
	add_cached_login_test_product(cache, "login-old", "login.ins", 1)
	add_cached_login_test_product(cache, "login-new", "login.ins", 2)
	add_cached_login_test_product(cache, "ordinary-old", None, 3)
	add_cached_login_test_product(cache, "ordinary-new", None, 4)
	cache._freeProductCacheSpace(cache.get_cache_dir_size("ordinary-old"))
	assert not (cache._product_cache_dir / "ordinary-old").exists()
	assert (cache._product_cache_dir / "ordinary-new").exists()
	cache._freeProductCacheSpace(cache.get_cache_dir_size("ordinary-new"))
	cache._freeProductCacheSpace(cache.get_cache_dir_size("login-old"))
	assert not (cache._product_cache_dir / "login-old").exists()
	assert (cache._product_cache_dir / "login-new").exists()


def test_cleanup_unknown_metadata_and_non_smart_behavior(smart_product_cache: ProductCacheService, monkeypatch: pytest.MonkeyPatch) -> None:
	cache = smart_product_cache
	add_cached_login_test_product(cache, "unknown", "login.ins", 1)
	add_cached_login_test_product(cache, "ordinary", None, 2)
	cache._state["cached_products"].pop("unknown")
	cache.trimProductCache()
	assert (cache._product_cache_dir / "unknown").exists()
	assert not (cache._product_cache_dir / "ordinary").exists()
	monkeypatch.setitem(State()._state, "smart_cache_active", False)
	cache.trimProductCache()
	assert not (cache._product_cache_dir / "unknown").exists()


def test_login_cache_inventory_survives_reset_and_restart(smart_product_cache: ProductCacheService) -> None:
	cache = smart_product_cache
	product = add_cached_login_test_product(cache, "login", "login.ins", 1)
	service = MagicMock()
	service.productOnClient_getObjects.return_value = []
	with (
		patch.object(ProductCacheService, "_updateConfig"),
		patch.object(ProductCacheService, "service_client", new_callable=PropertyMock, return_value=service),
		patch("opsiclientd.nonfree.CacheService.get_include_exclude_product_ids", return_value=([], [])),
		patch("opsiclientd.nonfree.CacheService.add_products_from_setup_after_install", return_value=[]),
	):
		cache._cacheProducts()
	assert cache._state["products"] == {}
	saved_state = deepcopy(cache._state)

	def update_config(instance: ProductCacheService) -> None:
		instance._storage_dir = cache._storage_dir
		instance._temp_dir = cache._temp_dir
		instance._product_cache_dir = cache._product_cache_dir
		instance._product_cache_target_size = cache._product_cache_target_size
		instance._product_cache_max_size = cache._product_cache_max_size
		instance._min_free_disk_space = cache._min_free_disk_space

	with (
		patch("opsiclientd.nonfree.CacheService.state") as cache_state,
		patch.object(ProductCacheService, "_updateConfig", update_config),
	):
		cache_state.get.return_value = saved_state
		restarted = ProductCacheService(opsiclientd=None)  # ty: ignore[invalid-argument-type]
		with restarted.use_cached_login_products([product]):
			pass


def test_legacy_inventory_metadata_uses_cached_version(smart_product_cache: ProductCacheService) -> None:
	cache = smart_product_cache
	product = add_cached_login_test_product(cache, "login--variant", "login.ins", 1)
	cache._state["cached_products"][product.id].pop("userLoginScript")
	service = MagicMock()
	service.product_getObjects.return_value = [
		LocalbootProduct(id=product.id, productVersion="2", packageVersion="1"),
		product,
	]
	with patch.object(ProductCacheService, "service_client", new_callable=PropertyMock, return_value=service):
		metadata = cache._cached_product_metadata(product.id)
		assert metadata is not None
		assert metadata["userLoginScript"] == "login.ins"
	service.product_getObjects.assert_called_once_with(
		id=product.id, productVersion="1", packageVersion="1", attributes=["id", "productVersion", "packageVersion", "userLoginScript"]
	)


def test_failed_recache_invalidates_previous_inventory(smart_product_cache: ProductCacheService, monkeypatch: pytest.MonkeyPatch) -> None:
	cache = smart_product_cache
	product = add_cached_login_test_product(cache, "login", "login.ins", 1)
	cache._state["products"] = {"login": deepcopy(cache._state["cached_products"]["login"])}
	monkeypatch.setitem(OpsiclientdConfig()._config["global"], "host_id", "client.opsi.test")
	with (
		patch.object(ProductCacheService, "service_client", new_callable=PropertyMock, return_value=MagicMock()),
		patch.object(cache, "_get_depot_source", side_effect=OSError("depot unavailable")),
		pytest.raises(OSError, match="depot unavailable"),
	):
		cache._cacheProduct(product.id, [product.id])
	assert product.id not in cache._state["cached_products"]
	assert cache._state["products"][product.id]["completed"] is None


@pytest.mark.parametrize("problem", ["missing", "incomplete", "failed", "version", "script", "file", "other-file", "manifest"])
def test_unusable_login_product_is_rejected(smart_product_cache: ProductCacheService, problem: str) -> None:
	cache = smart_product_cache
	product = add_cached_login_test_product(cache, "login", "login.ins", 1)
	entry = cache._state["cached_products"]["login"]
	if problem == "missing":
		cache._state["cached_products"].pop("login")
	elif problem == "incomplete":
		entry["completed"] = None
	elif problem == "failed":
		entry["failure"] = "download failed"
	elif problem == "version":
		entry["productVersion"] = "2"
	elif problem == "script":
		(cache._product_cache_dir / "login" / "login.ins").unlink()
	elif problem == "file":
		(cache._product_cache_dir / "login" / "login.ins").write_text("x", encoding="utf-8")
	elif problem == "other-file":
		(cache._product_cache_dir / "login" / "payload.bin").unlink()
	else:
		(cache._product_cache_dir / "login" / "login.files").unlink()
	with pytest.raises(ProductCacheException, match="login:"), cache.use_cached_login_products([product]):
		pytest.fail("Invalid cache was accepted")


def test_login_cache_lock_prevents_cleanup(smart_product_cache: ProductCacheService) -> None:
	cache = smart_product_cache
	product = add_cached_login_test_product(cache, "login", "login.ins", 1)
	started = threading.Event()
	finished = threading.Event()

	def cleanup() -> None:
		started.set()
		cache.clear_cache()
		finished.set()

	with cache.use_cached_login_products([product]):
		thread = threading.Thread(target=cleanup)
		thread.start()
		assert started.wait(2)
		assert not finished.wait(0.1)
		assert (cache._product_cache_dir / "login").exists()
	thread.join(timeout=2)
	assert finished.is_set()


def test_smart_login_validates_all_products_before_running(
	smart_product_cache: ProductCacheService, monkeypatch: pytest.MonkeyPatch
) -> None:
	cache = smart_product_cache
	first = add_cached_login_test_product(cache, "first", "login.ins", 1)
	second = add_cached_login_test_product(cache, "second", "login.ins", 2)
	thread = EventProcessingThread.__new__(EventProcessingThread)
	thread.opsiclientd = MagicMock()
	thread.event = MagicMock()
	thread.event.eventInfo = {"User": "testuser"}
	thread.setStatusMessage = MagicMock()
	thread.runActions = MagicMock()
	thread._should_cancel = False
	thread.opsiclientd.getCacheService.return_value.use_cached_login_products = cache.use_cached_login_products
	service = MagicMock()
	service.product_getObjects.return_value = [first, second]
	service.configState_getClientToDepotserver.return_value = [{"depotId": "depot.test"}]
	service.productOnDepot_getIdents.return_value = [
		{"productId": product.id, "productVersion": product.productVersion, "packageVersion": product.packageVersion}
		for product in (first, second)
	]
	service.productOnClient_getObjects.return_value = [
		ProductOnClient(productId=product.id, productType="LocalbootProduct", clientId="client.opsi.test", installationStatus="installed")
		for product in (first, second)
	]
	with (
		patch.object(EventProcessingThread, "service_client", new_callable=PropertyMock, return_value=service),
		patch("opsiclientd.EventProcessing.logger.exception") as log_exception,
	):
		thread.processUserLoginActions()
		thread.runActions.assert_called_once()
		thread.runActions.reset_mock()
		(cache._product_cache_dir / "second" / "login.ins").unlink()
		with pytest.raises(ProductCacheException, match="second"):
			thread.processUserLoginActions()
		assert "second" in str(log_exception.call_args)
		thread.runActions.assert_not_called()
		assert thread._should_cancel
		service.product_getObjects.return_value = []
		thread.processUserLoginActions()
		thread.runActions.assert_not_called()
		monkeypatch.setitem(State()._state, "smart_cache_active", False)
		service.product_getObjects.return_value = [first, second]
		service.productOnClient_getObjects.reset_mock()
		thread.processUserLoginActions()
		thread.runActions.assert_called_once()
		service.productOnClient_getObjects.assert_not_called()


def test_smart_login_ignores_products_not_installed_on_client(
	smart_product_cache: ProductCacheService, monkeypatch: pytest.MonkeyPatch
) -> None:
	cache = smart_product_cache
	installed = add_cached_login_test_product(cache, "installed", "login.ins", 1)
	not_installed = LocalbootProduct(id="not-installed", productVersion="1", packageVersion="1", userLoginScript="login.ins")
	unknown = LocalbootProduct(id="unknown", productVersion="1", packageVersion="1", userLoginScript="login.ins")
	no_state = LocalbootProduct(id="no-state", productVersion="1", packageVersion="1", userLoginScript="login.ins")
	products = [installed, not_installed, unknown, no_state]
	thread = EventProcessingThread.__new__(EventProcessingThread)
	thread.opsiclientd = MagicMock()
	thread.event = MagicMock()
	thread.event.eventInfo = {"User": "testuser"}
	thread.setStatusMessage = MagicMock()
	thread.runActions = MagicMock()
	thread._should_cancel = False
	thread.opsiclientd.getCacheService.return_value.use_cached_login_products = cache.use_cached_login_products
	service = MagicMock()
	service.product_getObjects.return_value = products
	service.configState_getClientToDepotserver.return_value = [{"depotId": "depot.test"}]
	service.productOnDepot_getIdents.return_value = [
		{"productId": product.id, "productVersion": product.productVersion, "packageVersion": product.packageVersion}
		for product in products
	]
	service.productOnClient_getObjects.return_value = [
		ProductOnClient(productId=installed.id, productType="LocalbootProduct", clientId="client.opsi.test", installationStatus="installed")
	]
	monkeypatch.setitem(OpsiclientdConfig()._config["global"], "host_id", "client.opsi.test")
	with patch.object(EventProcessingThread, "service_client", new_callable=PropertyMock, return_value=service):
		thread.processUserLoginActions()
		thread.runActions.assert_called_once()
		assert [product.id for product in thread.runActions.call_args.args[0]] == [product.id for product in products]
		service.productOnClient_getObjects.assert_called_once_with(
			clientId="client.opsi.test",
			productType="LocalbootProduct",
			installationStatus="installed",
			productId=[product.id for product in products],
			attributes=["productId"],
		)
		thread.runActions.reset_mock()
		service.productOnClient_getObjects.return_value = []
		thread.processUserLoginActions()
		thread.runActions.assert_called_once()
		thread.runActions.reset_mock()
		service.productOnClient_getObjects.side_effect = RuntimeError("service unavailable")
		with pytest.raises(RuntimeError, match="service unavailable"):
			thread.processUserLoginActions()
		thread.runActions.assert_not_called()
		assert thread._should_cancel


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
		# The caching state is reported in actionProgress
		cache_attributes_available = False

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
		assert product_cache_service._state["cached_products"][products[1].id]["productVersion"] == products[1].productVersion
		assert product_cache_service._state["cached_products"][products[1].id]["completed"]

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
	service_client.cache_attributes_available = False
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


CLIENT_ID = "client1.opsi.test"
DEPOT_ID = "depot1.opsi.test"


class FakeConfigService:
	"""Config server that supports the cache attributes and keeps them like opsiconfd. Attributes that are None stay unchanged."""

	cache_attributes_available = True

	def __init__(self, depot_path: Path, action_product_ids: set[str]) -> None:
		self.depot_path = depot_path
		self.action_product_ids = action_product_ids
		self.cache_attributes: dict[str, dict[str, Any]] = {}
		# Pending pre-cache requests: installation status, product version and package version of the client
		self.cache_requests: dict[str, tuple[str, str | None, str | None]] = {}
		# Products with a user login script and products that are installed on the client
		self.login_product_ids: set[str] = set()
		self.installed_product_ids: set[str] = set()
		self.updates: list[ProductOnClient] = []
		self.package_version = "1"

	def productOnClient_updateObjects(self, productOnClients: list[ProductOnClient]) -> None:
		for product_on_client in productOnClients:
			self.updates.append(product_on_client)
			if product_on_client.cacheRequest == "none":
				self.cache_requests.pop(product_on_client.productId, None)
			values = {
				attribute: getattr(product_on_client, attribute)
				for attribute in ("cacheStatus", "cacheVersion", "cacheInfo")
				if getattr(product_on_client, attribute) is not None
			}
			if values:
				self.cache_attributes.setdefault(product_on_client.productId, {}).update(values)

	def productOnClient_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[ProductOnClient]:
		if "cacheRequest" in filter:
			return [
				ProductOnClient(
					productId=product_id,
					productType="LocalbootProduct",
					clientId=CLIENT_ID,
					cacheRequest="cache",
					installationStatus=installation_status,
					productVersion=product_version,
					packageVersion=package_version,
				)
				for product_id, (installation_status, product_version, package_version) in sorted(self.cache_requests.items())
				if not filter.get("productId") or product_id in filter["productId"]
			]
		if "installationStatus" in filter:
			return [
				ProductOnClient(productId=product_id, productType="LocalbootProduct", clientId=CLIENT_ID, installationStatus="installed")
				for product_id in sorted(self.installed_product_ids)
				if product_id in filter["productId"]
			]
		if "cacheStatus" in filter:
			return [
				ProductOnClient(productId=product_id, productType="LocalbootProduct", clientId=CLIENT_ID, **values)
				for product_id, values in self.cache_attributes.items()
				if values.get("cacheStatus") in filter["cacheStatus"]
			]
		return [
			ProductOnClient(productId=product_id, productType="LocalbootProduct", clientId=CLIENT_ID, actionRequest="setup")
			for product_id in sorted(self.action_product_ids)
		]

	def productOnDepot_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[ProductOnDepot]:
		return [
			ProductOnDepot(
				depotId=DEPOT_ID,
				productType="LocalbootProduct",
				productId=path.name,
				productVersion="1.0",
				packageVersion=self.package_version,
			)
			for path in sorted(self.depot_path.iterdir())
			if "productId" not in filter
			or path.name in ([filter["productId"]] if isinstance(filter["productId"], str) else filter["productId"])
		]

	def product_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[Product]:
		if "userLoginScript" in filter:
			return [
				LocalbootProduct(
					id=product_id,
					productVersion="1.0",
					packageVersion=self.package_version,
					name=product_id,
					userLoginScript="login.opsiscript",
				)
				for product_id in sorted(self.login_product_ids)
			]
		return [LocalbootProduct(id=filter["id"], productVersion="1.0", packageVersion=self.package_version, name=filter["id"])]

	def host_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[Host]:
		return [OpsiDepotserver(id=DEPOT_ID, depotRemoteUrl=f"file://{self.depot_path}")]

	def config_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[Config]:
		return []

	def configState_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[ConfigState]:
		return []

	def configState_getClientToDepotserver(self, **filter: Any) -> list[dict[str, str]]:
		return [{"clientId": CLIENT_ID, "depotId": DEPOT_ID}]

	def user_getCredentials(self, username: str | None = None, hostId: str | None = None) -> dict[str, str]:
		return {"password": "secret", "rsaPrivateKey": ""}

	def connected(self) -> bool:
		return True

	def status(self, product_id: str) -> tuple[str | None, str | None, str | None]:
		"""Status, version and info of a product as they are stored on the server."""
		values = self.cache_attributes.get(product_id, {})
		return (values.get("cacheStatus"), values.get("cacheVersion"), values.get("cacheInfo"))

	def reported(self, product_id: str) -> list[tuple[str | None, str | None]]:
		"""Status and version of the updates for a product, in the order they were sent."""
		return [(poc.cacheStatus, poc.cacheVersion) for poc in self.updates if poc.productId == product_id]


@dataclass
class CacheStatusEnvironment:
	service: ProductCacheService
	config_service: FakeConfigService
	depot_path: Path

	def write_depot_product(self, product_id: str, content: bytes) -> None:
		"""Create or change a product on the depot, the version stays the same."""
		product_path = self.depot_path / product_id
		product_path.mkdir(exist_ok=True)
		(product_path / "data.bin").write_bytes(content)
		create_package_content_file(product_path)

	def cache_products(self, *action_product_ids: str) -> None:
		self.config_service.action_product_ids = set(action_product_ids)
		self.config_service.updates.clear()
		self.service._cacheProducts()


@pytest.fixture
def cache_status_environment(tmp_path: Path) -> Iterator[CacheStatusEnvironment]:
	opsiclientd_config = OpsiclientdConfig()
	opsiclientd_config.set("global", "host_id", CLIENT_ID)
	opsiclientd_config.set("depot_server", "master_depot_id", DEPOT_ID)
	opsiclientd_config.set("global", "state_file", str(tmp_path / "state.json"))
	State().start()
	State().set("product_cache_service", {})

	storage_dir = tmp_path / "storage"
	depot_path = tmp_path / "server" / "depot"
	depot_path.mkdir(parents=True)

	def update_config(self: ProductCacheService) -> None:
		self._storage_dir = storage_dir
		self._temp_dir = storage_dir / "tmp"
		self._product_cache_dir = storage_dir / "depot"
		self._product_cache_target_size = 1_000_000_000
		self._product_cache_max_size = 1_000_000_000
		self._min_free_disk_space = 0

	def disk_space_usage(path: Path | str) -> DiskSpaceUsage:
		return DiskSpaceUsage(capacity=100_000_000_000, available=50_000_000_000, used=50_000_000_000, usage=0.5)

	config_service = FakeConfigService(depot_path, set())
	with (
		patch("opsiclientd.nonfree.CacheService.get_disk_space_usage", disk_space_usage),
		patch("opsiclientd.nonfree.CacheService.ProductCacheService._updateConfig", update_config),
		patch("opsiclientd.nonfree.CacheService.ProductCacheService.service_client", config_service),
	):
		environment = CacheStatusEnvironment(ProductCacheService(opsiclientd=None), config_service, depot_path)  # ty: ignore[invalid-argument-type]
		for product_id in ("opsi-script", "prod1", "prod2"):
			environment.write_depot_product(product_id, product_id.encode("ascii"))
		yield environment


def test_cache_status_is_reported_when_products_are_cached(cache_status_environment: CacheStatusEnvironment) -> None:
	environment = cache_status_environment

	environment.cache_products("prod1")

	assert environment.config_service.reported("prod1") == [("caching", "1.0-1"), ("cached", "1.0-1")]
	assert environment.config_service.status("prod1") == ("cached", "1.0-1", "")
	# Products that are cached without an action request are reported as well
	assert environment.config_service.status("opsi-script") == ("cached", "1.0-1", "")
	assert environment.config_service.status("prod2") == (None, None, None)
	# The caching state is not reported in actionProgress
	assert all(poc.actionProgress is None and poc.actionResult is None for poc in environment.config_service.updates)


def test_cache_status_is_not_reported_again_if_nothing_is_downloaded(cache_status_environment: CacheStatusEnvironment) -> None:
	environment = cache_status_environment
	environment.cache_products("prod1")

	environment.cache_products("prod1")

	assert environment.config_service.updates == []
	assert environment.config_service.status("prod1") == ("cached", "1.0-1", "")


def test_cache_status_changes_to_caching_if_files_of_cached_product_changed(cache_status_environment: CacheStatusEnvironment) -> None:
	environment = cache_status_environment
	environment.cache_products("prod1")
	environment.write_depot_product("prod1", b"changed content with the same version")

	environment.cache_products("prod1")

	assert environment.config_service.reported("prod1") == [("caching", "1.0-1"), ("cached", "1.0-1")]
	assert environment.config_service.reported("prod2") == []


def test_cache_status_reports_failure_and_clears_info_when_caching_succeeds_again(cache_status_environment: CacheStatusEnvironment) -> None:
	environment = cache_status_environment
	synchronize = DepotToLocalDirectorySynchronizer.synchronize

	def failing_synchronize(self: DepotToLocalDirectorySynchronizer, *args: Any, **kwargs: Any) -> None:
		if self._productIds == ["prod1"]:
			raise RuntimeError("download failed")
		synchronize(self, *args, **kwargs)

	with patch.object(DepotToLocalDirectorySynchronizer, "synchronize", failing_synchronize):
		environment.cache_products("prod1")

	assert environment.config_service.reported("prod1") == [("caching", "1.0-1"), ("failed", "1.0-1")]
	status, version, info = environment.config_service.status("prod1")
	assert (status, version) == ("failed", "1.0-1")
	assert info is not None
	assert "download failed" in info
	# The action of the product cannot be processed, the action processor has no action
	assert [poc.actionResult for poc in environment.config_service.updates if poc.productId == "prod1"] == [None, "failed"]
	assert [poc.actionResult for poc in environment.config_service.updates if poc.productId == "opsi-script"] == [None, None]

	environment.cache_products("prod1")

	assert environment.config_service.status("prod1") == ("cached", "1.0-1", "")


def test_cache_status_cached_is_kept_for_products_that_are_no_longer_to_be_cached(cache_status_environment: CacheStatusEnvironment) -> None:
	environment = cache_status_environment
	environment.cache_products("prod1", "prod2")
	assert environment.config_service.status("prod2")[0] == "cached"

	environment.cache_products("prod1")

	assert environment.config_service.reported("prod2") == []
	assert environment.config_service.status("prod2") == ("cached", "1.0-1", "")

	# Nothing to cache at all
	environment.cache_products()

	assert environment.config_service.updates == []
	assert environment.config_service.status("prod1")[0] == "cached"
	assert environment.config_service.status("opsi-script")[0] == "cached"


def test_cache_status_is_reset_for_products_without_complete_cache_entry_that_are_no_longer_to_be_cached(
	cache_status_environment: CacheStatusEnvironment,
) -> None:
	environment = cache_status_environment
	environment.cache_products("prod1", "prod2")
	environment.config_service.cache_attributes["prod1"].update({"cacheStatus": "failed", "cacheInfo": "download failed"})
	shutil.rmtree(environment.service._product_cache_dir / "prod2")

	environment.cache_products()

	assert environment.config_service.reported("prod1") == [("none", None)]
	assert environment.config_service.reported("prod2") == [("none", None)]
	assert environment.config_service.status("prod1")[0] == "none"
	assert environment.config_service.status("prod2")[0] == "none"
	assert environment.config_service.status("opsi-script")[0] == "cached"


def test_cache_status_is_reset_when_cache_entries_are_deleted(cache_status_environment: CacheStatusEnvironment) -> None:
	environment = cache_status_environment
	environment.cache_products("prod1", "prod2")
	environment.config_service.updates.clear()

	freed_space = environment.service._freeProductCacheSpace(needed_space=1, needed_products=["opsi-script", "prod2"], strict=False)

	assert freed_space > 0
	assert [poc.productId for poc in environment.config_service.updates] == ["prod1"]
	assert environment.config_service.status("prod1")[0] == "none"
	assert environment.config_service.status("prod2")[0] == "cached"

	environment.service.clear_cache()

	assert environment.config_service.status("prod2")[0] == "none"
	assert environment.config_service.status("opsi-script")[0] == "none"


def test_cache_status_deletion_is_not_reported_if_config_server_does_not_support_cache_attributes(
	cache_status_environment: CacheStatusEnvironment,
) -> None:
	environment = cache_status_environment
	environment.config_service.cache_attributes_available = False
	environment.cache_products("prod1")
	environment.config_service.updates.clear()

	environment.service.clear_cache()

	assert environment.config_service.updates == []
	assert environment.config_service.cache_attributes == {}


@pytest.fixture
def pre_cache_environment(cache_status_environment: CacheStatusEnvironment) -> CacheStatusEnvironment:
	State().set("smart_cache_active", True)
	return cache_status_environment


def cached_product_ids(environment: CacheStatusEnvironment) -> set[str]:
	return {path.name for path in (environment.service._product_cache_dir).iterdir()}


def test_pre_cache_products_are_cached_after_action_products(pre_cache_environment: CacheStatusEnvironment) -> None:
	environment = pre_cache_environment
	environment.config_service.cache_requests = {"prod2": ("not_installed", None, None)}
	cached_order: list[str] = []
	cache_product = ProductCacheService._cacheProduct

	def recording_cache_product(self: ProductCacheService, product_id: str, needed_products: list[str], **kwargs: Any) -> None:
		cached_order.append(product_id)
		cache_product(self, product_id, needed_products, **kwargs)

	with patch.object(ProductCacheService, "_cacheProduct", recording_cache_product):
		environment.cache_products("prod1")

	assert cached_order == ["prod1", "opsi-script", "prod2"]
	assert environment.config_service.status("prod2") == ("cached", "1.0-1", "")
	assert environment.service.getState()["products_cached"] is True
	# The request stays pending until the product is installed, the client does not write other attributes
	assert environment.config_service.cache_requests == {"prod2": ("not_installed", None, None)}
	assert all(
		poc.actionProgress is None and poc.actionResult is None and poc.cacheRequest is None for poc in environment.config_service.updates
	)


@pytest.mark.parametrize("problem", ["smart_cache_inactive", "attributes_not_supported"])
def test_pre_cache_requests_are_ignored_if_not_supported(pre_cache_environment: CacheStatusEnvironment, problem: str) -> None:
	environment = pre_cache_environment
	if problem == "smart_cache_inactive":
		State().set("smart_cache_active", False)
	else:
		environment.config_service.cache_attributes_available = False
	environment.config_service.cache_requests = {"prod2": ("not_installed", None, None)}

	environment.cache_products("prod1")

	assert cached_product_ids(environment) == {"prod1", "opsi-script"}
	assert environment.config_service.cache_requests == {"prod2": ("not_installed", None, None)}
	assert environment.service._known_pre_cache_product_ids() == set()


def test_fulfilled_pre_cache_requests_are_not_reset_by_caching_run(pre_cache_environment: CacheStatusEnvironment) -> None:
	environment = pre_cache_environment
	environment.config_service.cache_requests = {
		"prod1": ("installed", "1.0", "1"),
		"prod2": ("installed", "0.9", "1"),
		"prod3": ("not_installed", None, None),
	}
	environment.write_depot_product("prod3", b"prod3")

	environment.cache_products()

	# An installed product can be requested to be cached again, the request is only reset after its actions were processed
	assert cached_product_ids(environment) == {"prod1", "prod2", "prod3"}
	assert environment.config_service.cache_requests.keys() == {"prod1", "prod2", "prod3"}
	assert [poc for poc in environment.config_service.updates if poc.cacheRequest is not None] == []
	assert environment.service._known_pre_cache_product_ids() == {"prod1", "prod2", "prod3"}
	# Without action products the result of the run does not change
	assert environment.service.getState()["products_cached"] is False


def test_pre_cache_request_of_product_missing_on_depot_fails_and_stays_pending(pre_cache_environment: CacheStatusEnvironment) -> None:
	environment = pre_cache_environment
	environment.config_service.cache_requests = {"missing": ("not_installed", None, None), "prod2": ("not_installed", None, None)}

	environment.cache_products("prod1")

	status, _, info = environment.config_service.status("missing")
	assert status == "failed"
	assert info is not None
	assert "not found" in info
	assert environment.config_service.status("prod2")[0] == "cached"
	assert environment.config_service.cache_requests.keys() == {"missing", "prod2"}
	assert environment.service._known_pre_cache_product_ids() == {"missing", "prod2"}
	assert environment.service.last_errors == []
	assert environment.service.getState()["products_cached"] is True


def test_pre_cache_failure_does_not_affect_action_products(pre_cache_environment: CacheStatusEnvironment) -> None:
	environment = pre_cache_environment
	environment.config_service.cache_requests = {"prod2": ("not_installed", None, None)}
	synchronize = DepotToLocalDirectorySynchronizer.synchronize

	def failing_synchronize(self: DepotToLocalDirectorySynchronizer, *args: Any, **kwargs: Any) -> None:
		if self._productIds == ["prod2"]:
			raise RuntimeError("download failed")
		synchronize(self, *args, **kwargs)

	with patch.object(DepotToLocalDirectorySynchronizer, "synchronize", failing_synchronize):
		environment.cache_products("prod1")

	assert environment.config_service.status("prod2")[0] == "failed"
	assert environment.config_service.status("prod1")[0] == "cached"
	assert environment.service.last_errors == []
	assert environment.service.getState()["products_cached"] is True
	assert environment.config_service.cache_requests.keys() == {"prod2"}


def test_pre_cache_of_mshotfix_includes_package_of_the_system(pre_cache_environment: CacheStatusEnvironment) -> None:
	environment = pre_cache_environment
	environment.write_depot_product("mshotfix", b"mshotfix")
	environment.write_depot_product("mshotfix-win11", b"mshotfix-win11")
	environment.config_service.cache_requests = {"mshotfix": ("not_installed", None, None)}

	with patch("opsiclientd.nonfree.CacheService.get_mshotfix_package_name", return_value="mshotfix-win11"):
		environment.cache_products()

	assert cached_product_ids(environment) == {"mshotfix", "mshotfix-win11"}
	assert environment.service._known_pre_cache_product_ids() == {"mshotfix", "mshotfix-win11"}


def test_request_during_pre_caching_interrupts_it_and_caches_action_products_first(pre_cache_environment: CacheStatusEnvironment) -> None:
	environment = pre_cache_environment
	service = environment.service
	environment.config_service.cache_requests = {"prod2": ("not_installed", None, None)}
	cached_order: list[str] = []
	observed: list[tuple[bool, bool]] = []
	cache_product = ProductCacheService._cacheProduct

	def observing_cache_product(self: ProductCacheService, product_id: str, needed_products: list[str], **kwargs: Any) -> None:
		cached_order.append(product_id)
		if product_id == "prod2" and not observed:
			# Pre-caching is not caching of action products, a request during pre-caching is handled with priority
			observed.append((self.isWorking(), self.isCachingActionProducts()))
			self.cacheProducts()
			observed.append((self.isWorking(), self.isCachingActionProducts()))
		cache_product(self, product_id, needed_products, **kwargs)

	with patch.object(ProductCacheService, "_cacheProduct", observing_cache_product):
		environment.cache_products("prod1")

	assert observed == [(True, False), (True, True)]
	# The run starts over with the action products, pre-caching is continued afterwards
	assert cached_order == ["prod1", "opsi-script", "prod2", "prod1", "opsi-script", "prod2"]
	assert environment.config_service.status("prod2")[0] == "cached"
	assert service.isWorking() is False
	assert service._cache_products_requested is False


def test_pre_caching_is_interrupted_if_cache_dir_is_needed_and_resumed(pre_cache_environment: CacheStatusEnvironment) -> None:
	environment = pre_cache_environment
	service = environment.service
	environment.config_service.cache_requests = {"prod2": ("not_installed", None, None)}
	cached_order: list[str] = []
	cache_dir_access_finished = threading.Event()
	cache_product = ProductCacheService._cacheProduct

	def access_cache_dir() -> None:
		with service._cache_dir_access():
			pass
		cache_dir_access_finished.set()

	def observing_cache_product(self: ProductCacheService, product_id: str, needed_products: list[str], **kwargs: Any) -> None:
		cached_order.append(product_id)
		if product_id != "prod2" or cached_order.count("prod2") > 1:
			cache_product(self, product_id, needed_products, **kwargs)
			return
		# E.g. login scripts or trimming need the cache directory while the product is cached
		with self._cache_dir_lock:
			thread = threading.Thread(target=access_cache_dir)
			thread.start()
			while self._cache_dir_waiters == 0:
				time.sleep(0.01)
			cache_product(self, product_id, needed_products, **kwargs)
		thread.join(timeout=10)

	with patch.object(ProductCacheService, "_cacheProduct", observing_cache_product):
		environment.cache_products("prod1")

	assert cache_dir_access_finished.is_set()
	# Action products are not cached again
	assert cached_order == ["prod1", "opsi-script", "prod2", "prod2"]
	assert environment.config_service.status("prod2")[0] == "cached"
	assert service._cache_dir_waiters == 0


def test_pre_caching_ends_if_service_is_stopped(pre_cache_environment: CacheStatusEnvironment) -> None:
	environment = pre_cache_environment
	environment.config_service.cache_requests = {"prod2": ("not_installed", None, None)}
	cache_product = ProductCacheService._cacheProduct

	def stopping_cache_product(self: ProductCacheService, product_id: str, needed_products: list[str], **kwargs: Any) -> None:
		if product_id == "prod2":
			self.stop()
		cache_product(self, product_id, needed_products, **kwargs)

	with patch.object(ProductCacheService, "_cacheProduct", stopping_cache_product):
		environment.cache_products()

	assert environment.config_service.status("prod2")[0] != "cached"
	assert environment.service.isWorking() is False


def test_pre_cache_entries_are_protected_from_trimming_and_deleted_last(pre_cache_environment: CacheStatusEnvironment) -> None:
	environment = pre_cache_environment
	service = environment.service
	environment.config_service.cache_requests = {"prod2": ("not_installed", None, None)}
	environment.cache_products("prod1")
	assert cached_product_ids(environment) == {"opsi-script", "prod1", "prod2"}

	service._product_cache_target_size = 0
	service.trimProductCache(needed_products=["opsi-script"])

	assert cached_product_ids(environment) == {"opsi-script", "prod2"}

	# Space for an action product is taken from pre-cache entries only if nothing else can be deleted
	environment.cache_products("prod1")
	assert cached_product_ids(environment) == {"opsi-script", "prod1", "prod2"}
	service._freeProductCacheSpace(needed_space=1, needed_products=[], strict=False)
	assert "prod2" in cached_product_ids(environment)
	service._freeProductCacheSpace(needed_space=1_000_000, needed_products=[], strict=False)
	assert cached_product_ids(environment) == set()


def test_reset_fulfilled_cache_requests_after_actions(pre_cache_environment: CacheStatusEnvironment) -> None:
	environment = pre_cache_environment
	service = environment.service
	environment.config_service.cache_requests = {
		"prod1": ("not_installed", None, None),
		"prod2": ("not_installed", None, None),
		"prod3": ("not_installed", None, None),
	}
	environment.write_depot_product("prod3", b"prod3")
	environment.cache_products()
	assert service._known_pre_cache_product_ids() == {"prod1", "prod2", "prod3"}

	# The requests of prod2 and prod3 are fulfilled, but only prod1 and prod2 were processed by the event
	environment.config_service.cache_requests["prod1"] = ("installed", "1.0", "1")
	environment.config_service.cache_requests["prod2"] = ("installed", "1.0", "1")
	environment.config_service.cache_requests["prod3"] = ("installed", "1.0", "1")
	service.reset_fulfilled_cache_requests(["prod1", "prod2"])

	assert environment.config_service.cache_requests.keys() == {"prod3"}
	assert service._known_pre_cache_product_ids() == {"prod3"}

	# The request of a product that was not processed stays, also if it is requested again after it was reset
	environment.config_service.cache_requests["prod1"] = ("installed", "1.0", "1")
	service.reset_fulfilled_cache_requests(["prod2"])
	assert environment.config_service.cache_requests.keys() == {"prod1", "prod3"}


def test_known_pre_cache_products_survive_restart(pre_cache_environment: CacheStatusEnvironment) -> None:
	environment = pre_cache_environment
	environment.config_service.cache_requests = {"prod2": ("not_installed", None, None)}
	environment.cache_products()

	restarted = ProductCacheService(opsiclientd=None)  # ty: ignore[invalid-argument-type]

	assert restarted._known_pre_cache_product_ids() == {"prod2"}


def test_installed_login_products_are_cached_without_request(pre_cache_environment: CacheStatusEnvironment) -> None:
	environment = pre_cache_environment
	service = environment.service
	environment.write_depot_product("prod3", b"prod3")
	environment.config_service.login_product_ids = {"prod1", "prod2"}
	environment.config_service.installed_product_ids = {"prod1", "prod3"}

	environment.cache_products()

	# Only prod1 is a login product that is installed, prod3 has no login script and prod2 is not installed
	assert cached_product_ids(environment) == {"prod1"}
	assert environment.config_service.status("prod1") == ("cached", "1.0-1", "")
	assert service._known_pre_cache_product_ids() == {"prod1"}
	assert all(poc.actionProgress is None and poc.actionResult is None for poc in environment.config_service.updates)

	# The entry is protected from trimming, the status stays cached and the product is not downloaded again
	service._product_cache_target_size = 0
	service.trimProductCache()
	assert cached_product_ids(environment) == {"prod1"}
	environment.cache_products()
	assert environment.config_service.updates == []

	# After a restart the product is protected without a connection to the config server
	assert ProductCacheService(opsiclientd=None)._known_pre_cache_product_ids() == {"prod1"}  # ty: ignore[invalid-argument-type]

	# The product is no longer protected if it is not installed anymore
	environment.config_service.installed_product_ids = set()
	environment.cache_products()
	assert service._known_pre_cache_product_ids() == set()


def test_installed_login_products_are_not_cached_if_not_supported(pre_cache_environment: CacheStatusEnvironment) -> None:
	environment = pre_cache_environment
	environment.config_service.login_product_ids = {"prod1"}
	environment.config_service.installed_product_ids = {"prod1"}
	environment.cache_products()
	assert cached_product_ids(environment) == {"prod1"}

	State().set("smart_cache_active", False)
	environment.cache_products()

	assert environment.service._known_pre_cache_product_ids() == set()
	environment.config_service.cache_attributes_available = False
	State().set("smart_cache_active", True)
	environment.config_service.login_product_ids = {"prod2"}
	environment.config_service.installed_product_ids = {"prod2"}
	environment.cache_products()
	assert "prod2" not in cached_product_ids(environment)


def test_failure_to_determine_installed_login_products_does_not_affect_action_products(
	pre_cache_environment: CacheStatusEnvironment,
) -> None:
	environment = pre_cache_environment

	product_get_objects = FakeConfigService.product_getObjects

	def failing_product_get_objects(self: FakeConfigService, attributes: list[str] | None = None, **filter: Any) -> list[Product]:
		if "userLoginScript" in filter:
			raise RuntimeError("no connection")
		return product_get_objects(self, attributes, **filter)

	with patch.object(FakeConfigService, "product_getObjects", failing_product_get_objects):
		environment.cache_products("prod1")

	assert cached_product_ids(environment) == {"opsi-script", "prod1"}
	assert environment.service.last_errors == []


@contextmanager
def recorded_cached_products(environment: CacheStatusEnvironment) -> Generator[list[str]]:
	"""The products that are cached (downloaded or verified) while the context is active."""
	cached_products: list[str] = []
	cache_product = ProductCacheService._cacheProduct

	def recording_cache_product(self: ProductCacheService, product_id: str, needed_products: list[str], **kwargs: Any) -> None:
		cached_products.append(product_id)
		cache_product(self, product_id, needed_products, **kwargs)

	with patch.object(ProductCacheService, "_cacheProduct", recording_cache_product):
		yield cached_products


def test_current_pre_cache_product_is_not_verified_again(pre_cache_environment: CacheStatusEnvironment) -> None:
	environment = pre_cache_environment
	environment.config_service.cache_requests = {"prod2": ("not_installed", None, None)}
	environment.cache_products()

	# The recorded content survives a restart of the service
	environment.service = ProductCacheService(opsiclientd=None)  # ty: ignore[invalid-argument-type]
	with recorded_cached_products(environment) as cached_products:
		environment.cache_products()

	assert cached_products == []
	assert environment.config_service.updates == []
	assert environment.config_service.status("prod2") == ("cached", "1.0-1", "")


@pytest.mark.parametrize("change", ["content", "package_version", "no_record", "entry_deleted"])
def test_pre_cache_product_is_cached_again_if_it_is_not_current(pre_cache_environment: CacheStatusEnvironment, change: str) -> None:
	environment = pre_cache_environment
	environment.config_service.cache_requests = {"prod2": ("not_installed", None, None)}
	environment.cache_products()
	if change == "content":
		environment.write_depot_product("prod2", b"changed content with the same version")
	elif change == "package_version":
		environment.config_service.package_version = "2"
	elif change == "no_record":
		environment.service._state["cached_products"].pop("prod2")
	else:
		environment.service.clear_cache()

	with recorded_cached_products(environment) as cached_products:
		environment.cache_products()

	assert cached_products == ["prod2"]
	expected_version = "1.0-2" if change == "package_version" else "1.0-1"
	assert environment.config_service.status("prod2") == ("cached", expected_version, "")
	assert environment.service._state["cached_products"]["prod2"]["contentHash"]
