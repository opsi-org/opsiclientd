# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.

"""
opsiclientd.nonfree.CacheService

@copyright:	uib GmbH <info@uib.de>
"""

from __future__ import annotations

import os
import re
import shutil
import threading
import time
from collections.abc import Collection, Generator, Iterable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlparse
from urllib.request import url2pathname

from opsi.crypt.hash import hash_file
from opsi.crypt.secret import SecretAlphabet, generate_secret
from opsi.exception import OpsiServiceError
from opsi.logging import get_logger, log_context
from opsi.opsi.package import PackageContentFileEntryType, parse_package_content_file
from opsi.opsi.service.model.object import Product, ProductOnClient, ProductOnDepot
from opsi.opsi.service.model.type import to_bool, to_int, to_product_id_list
from opsi.retry import Retry, RetryConfig
from opsi.system.file.temp import TempDir

from opsiclientd.Config import Config
from opsiclientd.Events.SyncCompleted import SyncCompletedEventGenerator
from opsiclientd.Events.Utilities.Generators import getEventGenerators
from opsiclientd.Events.Windows.WinRT import WinRTNetworkStatusMonitor
from opsiclientd.impersonation import NetworkImpersonation
from opsiclientd.Message import ProgressSubjectProxy
from opsiclientd.nonfree.backend.rpc import CacheServiceRPC
from opsiclientd.nonfree.backend.sqlite import SQLiteBackend, SQLiteObjectBackendModificationTracker
from opsiclientd.nonfree.CacheBackend import ClientCacheBackend, add_products_from_setup_after_install
from opsiclientd.nonfree.depot_source import DepotSource, LocalDepotSource, WebDAVDepotSource, open_cifs_depot_source
from opsiclientd.nonfree.DepotSync import DepotToLocalDirectorySynchronizer, SynchronizationCancelled
from opsiclientd.OpsiService import PermanentServiceConnection, ServiceClient, get_service_client
from opsiclientd.State import State
from opsiclientd.SystemCheck import RUNNING_ON_DARWIN, RUNNING_ON_WINDOWS
from opsiclientd.Timeline import Timeline
from opsiclientd.utils import get_directory_size, get_disk_space_usage, get_include_exclude_product_ids, get_mshotfix_package_name

if TYPE_CHECKING:
	from opsiclientd.Opsiclientd import Opsiclientd

__all__ = ["CacheService", "ConfigCacheService", "ProductCacheService"]

config = Config()
state = State()
timeline = Timeline()
sync_completed_lock = threading.Lock()
RETENTION_HEARTBEAT_INTERVAL_DIFF = 10.0
MIN_HEARTBEAT_INTERVAL = 1.0
PRODUCT_CACHING_RETRY_INTERVAL = 60.0
CACHING_RETRY_CONFIG = RetryConfig(
	on=(OpsiServiceError, OSError),
	attempts=3,
	timeout=36000,
	wait_initial=10,
	wait_max=30,
)
logger = get_logger()


def get_content_file_hash(path: Path) -> str:
	"""Identity of the content of a package, the package content file lists the checksum of every file."""
	return hash_file(path, "blake3")


class CacheStatusValue(StrEnum):
	"""Values of the attribute cacheStatus of ProductOnClient."""

	NONE = "none"
	CACHING = "caching"
	CACHED = "cached"
	FAILED = "failed"


@dataclass(frozen=True)
class CacheStatus:
	"""Caching state of a product as reported to the config server."""

	status: CacheStatusValue
	version: str | None = None
	info: str = ""


class TransferSlotHeartbeat(threading.Thread):
	def __init__(self, depot_id: str, client_id: str) -> None:
		super().__init__(daemon=True)
		self.should_stop = False
		self.depot_id = depot_id
		self.client_id = client_id
		self.slot_id = None

	@property
	def service_client(self) -> ServiceClient:
		return PermanentServiceConnection().service_client

	def acquire(self) -> dict[str, str | float]:
		response = self.service_client.depot_acquireTransferSlot(self.depot_id, self.client_id, self.slot_id)  # ty: ignore[missing-attribute]
		self.slot_id = response.get("slot_id")
		logger.debug("Transfer slot Heartbeat %s, response: %s", self.slot_id, response)
		return response

	def release(self) -> None:
		response = self.service_client.depot_releaseTransferSlot(self.depot_id, self.client_id, self.slot_id)  # ty: ignore[missing-attribute]
		logger.debug("releaseTransferSlot response: %s", response)

	def run(self) -> None:
		try:
			while not self.should_stop:
				response = self.acquire()
				if not response.get("retention"):
					logger.error("TransferSlotHeartbeat lost transfer slot (and did not get new one)")
					raise ConnectionError("TransferSlotHeartbeat lost transfer slot (and did not get new one)")
				wait_time = max(float(response["retention"]) - RETENTION_HEARTBEAT_INTERVAL_DIFF, MIN_HEARTBEAT_INTERVAL)
				logger.debug("Waiting %s seconds before reaquiring slot", wait_time)
				end = datetime.now().astimezone() + timedelta(seconds=wait_time)
				while not self.should_stop and datetime.now().astimezone() < end:
					time.sleep(1.0)
		finally:
			if self.slot_id:
				self.release()


class CacheService(threading.Thread):
	def __init__(self, opsiclientd: Opsiclientd) -> None:
		threading.Thread.__init__(self, name="CacheService")
		self._opsiclientd = opsiclientd
		self._productCacheService: ProductCacheService | None = None
		self._product_cache_service_init_lock = threading.Lock()
		self._configCacheService: ConfigCacheService | None = None

	@property
	def service_client(self) -> ServiceClient:
		return PermanentServiceConnection(self._opsiclientd).service_client

	def stop(self) -> None:
		if self._productCacheService:
			self._productCacheService.stop()
		if self._configCacheService:
			self._configCacheService.stop()

	def initializeProductCacheService(self) -> None:
		with self._product_cache_service_init_lock:
			if not self._productCacheService:
				self._productCacheService = ProductCacheService(self._opsiclientd)
				self._productCacheService.start()

	def initializeConfigCacheService(self) -> None:
		if not self._configCacheService:
			self._configCacheService = ConfigCacheService(self._opsiclientd)
			self._configCacheService.start()

	def setConfigCacheObsolete(self) -> None:
		self.initializeConfigCacheService()
		assert self._configCacheService
		self._configCacheService.setObsolete()

	def setConfigCacheFaulty(self) -> None:
		self.initializeConfigCacheService()
		assert self._configCacheService
		self._configCacheService.setFaulty()

	def syncConfig(self, waitForEnding: bool = False, force: bool = False) -> None:
		self.initializeConfigCacheService()
		assert self._configCacheService
		if self._configCacheService.isWorking():
			logger.info("Already syncing config")
		else:
			logger.info("Trigger config sync")
			self._configCacheService.syncConfig(force)

		if waitForEnding:
			time.sleep(3)
			while self._configCacheService.isRunning() and self._configCacheService.isWorking():
				time.sleep(1)

	def syncConfigToServer(self, waitForEnding: bool = False) -> None:
		self.initializeConfigCacheService()
		assert self._configCacheService
		if self._configCacheService.isWorking():
			logger.info("Already syncing config")
			return
		logger.info("Trigger config sync to server")
		self._configCacheService.syncConfigToServer()

		if waitForEnding:
			time.sleep(3)
			while self._configCacheService.isRunning() and self._configCacheService.isWorking():
				time.sleep(1)

	def isConfigCacheServiceWorking(self) -> bool:
		self.initializeConfigCacheService()
		assert self._configCacheService
		return self._configCacheService.isWorking()

	def syncConfigFromServer(self, waitForEnding: bool = False) -> None:
		self.initializeConfigCacheService()
		assert self._configCacheService
		if self._configCacheService.isWorking():
			logger.info("Already syncing config")
			return

		logger.info("Trigger config sync from server")
		self._configCacheService.syncConfigFromServer()

		if waitForEnding:
			time.sleep(3)
			while self._configCacheService.isRunning() and self._configCacheService.isWorking():
				time.sleep(1)

	def configCacheCompleted(self) -> bool:
		try:
			self.initializeConfigCacheService()
		except Exception as cacheInitError:
			logger.info(cacheInitError, exc_info=True)
			logger.error(cacheInitError)
			return False

		assert self._configCacheService
		return bool(not self._configCacheService.isWorking() and self._configCacheService.getState().get("config_cached", False))

	def getConfigBackend(self) -> CacheServiceRPC:
		self.initializeConfigCacheService()
		assert self._configCacheService
		return self._configCacheService.getConfigBackend()

	def getConfigModifications(self) -> list[dict[str, Any]]:
		self.initializeConfigCacheService()
		assert self._configCacheService
		return self._configCacheService._backendTracker.getModifications()

	def isCachingActionProducts(self) -> bool:
		self.initializeProductCacheService()
		assert self._productCacheService
		return self._productCacheService.isCachingActionProducts()

	def reset_fulfilled_cache_requests(self, product_ids: Collection[str]) -> None:
		self.initializeProductCacheService()
		assert self._productCacheService
		self._productCacheService.reset_fulfilled_cache_requests(product_ids)

	def cacheProducts(
		self,
		waitForEnding: bool = False,
		waitForTransferSlot: bool = True,
		productProgressObserver: ProgressSubjectProxy | None = None,
		overallProgressObserver: ProgressSubjectProxy | None = None,
		dynamicBandwidth: bool = True,
		maxBandwidth: int = 0,
		fireSyncCompletedEvent: bool = True,
	) -> bool:
		logger.info(
			"Trigger product caching with waitForEnding=%s, waitForTransferSlot=%s, dynamicBandwidth=%s, maxBandwidth=%s",
			waitForEnding,
			waitForTransferSlot,
			dynamicBandwidth,
			maxBandwidth,
		)

		self.initializeProductCacheService()
		assert self._productCacheService
		if not self._productCacheService.isCachingActionProducts():
			if self._configCacheService and self._configCacheService.syncConfigToServerError:
				raise RuntimeError("Failed to cache products because config sync to server failed")

			logger.debug("Trigger product caching")
			self._productCacheService.setDynamicBandwidth(dynamicBandwidth)
			self._productCacheService.setMaxBandwidth(maxBandwidth)
			self._productCacheService.cacheProducts(
				productProgressObserver=productProgressObserver,
				overallProgressObserver=overallProgressObserver,
				fireSyncCompletedEvent=fireSyncCompletedEvent,
			)

		if not waitForEnding:
			logger.info("Not waiting for product caching to finish")
			return False

		time.sleep(10)

		while self._productCacheService.isRunning():
			if self._productCacheService.isWaitingForTransferSlot() and not waitForTransferSlot:
				logger.notice("Product caching is waiting for transfer slot, but waitForTransferSlot is False, returning")
				return False
			if not self._productCacheService.isCachingActionProducts():
				logger.info("Product caching finished")
				return True
			time.sleep(1)

		return False

	def productCacheCompleted(self, configService: ServiceClient, productIds: list[str], checkCachedProductVersion: bool = False) -> bool:
		logger.debug("productCacheCompleted: configService=%s productIds=%s", configService, productIds)
		if not productIds:
			return True

		workingWithCachedConfig = configService.service_is_opsiclientd()

		self.initializeProductCacheService()
		assert self._productCacheService

		masterDepotId = config.get("depot_server", "master_depot_id")
		if workingWithCachedConfig:
			depotIds = []
			for depot in configService.host_getObjects(type="OpsiDepotserver"):  # ty: ignore[missing-attribute]
				depotIds.append(depot.id)
			if masterDepotId not in depotIds:
				self.setConfigCacheFaulty()
				raise RuntimeError(
					f"Config cache problem: depot '{masterDepotId}' not available in cached depots: {depotIds}."
					" Probably the depot was switched after the last config sync from server."
				)

		productOnDepots = {
			productOnDepot.productId: productOnDepot
			for productOnDepot in configService.productOnDepot_getObjects(depotId=masterDepotId, productId=productIds)  # ty: ignore[missing-attribute]
		}
		logger.trace("productCacheCompleted: productOnDepots=%s", productOnDepots)

		pcsState = self._productCacheService.getState()
		logger.debug("productCacheCompleted: productCacheService state=%s", pcsState)
		productCacheState = pcsState.get("products", {})

		for productId in productIds:
			try:
				productOnDepot = productOnDepots[productId]
			except KeyError as err:
				# Problem with cached config
				if workingWithCachedConfig:
					self.setConfigCacheFaulty()
					raise RuntimeError(f"Config cache problem: product '{productId}' not available on depot '{masterDepotId}'") from err
				raise RuntimeError(f"Product '{productId}' not available on depot '{masterDepotId}'") from err

			productState = productCacheState.get(productId)
			if not productState:
				logger.info(
					"Caching of product '%s_%s-%s' not yet started", productId, productOnDepot.productVersion, productOnDepot.packageVersion
				)
				return False

			failure = productState.get("failure")
			if failure:
				logger.info(
					"Caching of product '%s_%s-%s' failed (got state: %s)",
					productId,
					productOnDepot.productVersion,
					productOnDepot.packageVersion,
					productState,
				)
				return False

			if not productState.get("completed"):
				logger.info(
					"Caching of product '%s_%s-%s' not yet completed (got state: %s)",
					productId,
					productOnDepot.productVersion,
					productOnDepot.packageVersion,
					productState,
				)
				return False

			if (productState.get("productVersion") != productOnDepot.productVersion) or (
				productState.get("packageVersion") != productOnDepot.packageVersion
			):
				logger.warning(
					"Product '%s_%s-%s' on depot but different version cached (got state: %s)",
					productId,
					productOnDepot.productVersion,
					productOnDepot.packageVersion,
					productState,
				)
				if checkCachedProductVersion:
					return False
				logger.warning("Ignoring version difference")

		return True

	def getProductCacheState(self) -> dict[str, Any]:
		self.initializeProductCacheService()
		assert self._productCacheService
		return self._productCacheService.getState()

	def getConfigCacheState(self) -> dict[str, Any]:
		self.initializeConfigCacheService()
		assert self._configCacheService
		return self._configCacheService.getState()

	def getProductCacheDir(self) -> str:
		self.initializeProductCacheService()
		assert self._productCacheService
		return self._productCacheService.getProductCacheDir()

	def clear_product_cache(self) -> None:
		self.initializeProductCacheService()
		assert self._productCacheService
		return self._productCacheService.clear_cache()

	def trim_product_cache(self, needed_products: list[str] | None = None) -> None:
		logger.notice("Trimming product cache, keeping products: %s", needed_products)
		self.initializeProductCacheService()
		assert self._productCacheService
		return self._productCacheService.trimProductCache(needed_products=needed_products)

	@contextmanager
	def use_cached_login_products(self, products: list[Product]) -> Generator[None]:
		self.initializeProductCacheService()
		assert self._productCacheService
		with self._productCacheService.use_cached_login_products(products):
			yield


def init_from_service(service_client: ServiceClient) -> None:
	try:
		info = service_client.backend_getLicensingInfo(licenses=False, legacy_modules=False, dates=False)  # ty: ignore[missing-attribute]
		logger.debug("Got licensing info from service: %s", info)
		if "vpn" not in info["available_modules"]:
			raise RuntimeError("WAN/VPN module not licensed")
	except Exception as err:
		raise RuntimeError(f"Failed to initialize from service: {err}") from err

	try:
		if not service_client.service_is_opsiclientd():
			client_to_depotservers = service_client.configState_getClientToDepotserver(  # ty: ignore[missing-attribute]
				clientIds=config.get("global", "host_id")
			)
			if not client_to_depotservers:
				raise RuntimeError(f"Failed to get depotserver for client '{config.get('global', 'host_id')}'")
			depot_id = client_to_depotservers[0]["depotId"]
			config.set("depot_server", "master_depot_id", depot_id)
			config.updateConfigFile()
	except Exception as err:
		logger.warning(err)


class ConfigCacheService(threading.Thread):
	def __init__(self, opsiclientd: Opsiclientd) -> None:
		try:
			threading.Thread.__init__(self, name="ConfigCacheService")
			self.opsiclientd = opsiclientd

			self._configBackend: CacheServiceRPC | None = None
			self._configCacheDir = os.path.join(config.get("cache_service", "storage_dir"), "config")
			self._opsiPasswdFile = os.path.join(self._configCacheDir, "cached_passwd")
			self._auditHardwareConfigFile = os.path.join(self._configCacheDir, "cached_opsihwaudit.json")
			self._configValuesCacheFile = os.path.join(self._configCacheDir, "cached_configvalues.json")
			self._productPropertyValuesCacheFile = os.path.join(self._configCacheDir, "cached_productpropertyvalues.json")

			self._stopped = False
			self._running = False
			self._working = False
			self._state: dict[str, Any] = {}

			self._syncConfigFromServerRequested = False
			self._syncConfigToServerError: Exception | None = None
			self._syncConfigToServerRequested = False
			self._forceSync = False

			if not os.path.exists(self._configCacheDir):
				logger.notice("Creating config cache dir '%s'", self._configCacheDir)
				os.makedirs(self._configCacheDir)

			ccss = state.get("config_cache_service")
			if ccss:
				self._state = ccss

			self.initBackends()
		except Exception as err:
			logger.exception(err)
			try:
				self.setObsolete()
			except Exception:
				pass
			raise

	@property
	def service_client(self) -> ServiceClient:
		return PermanentServiceConnection(self.opsiclientd).main_service_client

	@property
	def syncConfigToServerError(self) -> Exception | None:
		return self._syncConfigToServerError

	def initBackends(self) -> None:
		clientId = config.get("global", "host_id")
		depot_id = config.get("depot_server", "master_depot_id") or config.get("depot_server", "depot_id")
		backendArgs = {
			"opsiPasswdFile": self._opsiPasswdFile,
			"auditHardwareConfigFile": self._auditHardwareConfigFile,
			"configValuesCacheFile": self._configValuesCacheFile,
			"productPropertyValuesCacheFile": self._productPropertyValuesCacheFile,
			"depotId": depot_id,
		}
		self._workBackend = SQLiteBackend(database=os.path.join(self._configCacheDir, "work.sqlite"), **backendArgs)
		self._workBackend.backend_createBase()

		self._snapshotBackend = SQLiteBackend(database=os.path.join(self._configCacheDir, "snapshot.sqlite"), **backendArgs)
		self._snapshotBackend.backend_createBase()

		self._cacheBackend = ClientCacheBackend(
			workBackend=self._workBackend,
			snapshotBackend=self._snapshotBackend,
			clientId=clientId,
			backendInfo={"opsiVersion": self._state.get("server_version", "4.3.0.0"), "modules": {"valid": False}, "realmodules": {}},
			**backendArgs,
		)

		self._configBackend = CacheServiceRPC(self._cacheBackend)

		self._backendTracker = SQLiteObjectBackendModificationTracker(
			database=os.path.join(self._configCacheDir, "tracker.sqlite"), lastModificationOnly=True
		)
		self._cacheBackend.addBackendChangeListener(self._backendTracker)

	def getConfigBackend(self) -> CacheServiceRPC:
		assert self._configBackend
		return self._configBackend

	def getState(self) -> dict[str, Any]:
		_state = self._state
		_state["running"] = self.isRunning()
		_state["working"] = self.isWorking()
		return _state

	def setObsolete(self) -> None:
		self._state["config_cached"] = False
		state.set("config_cache_service", self._state)

	def setFaulty(self) -> None:
		self._forceSync = True
		self.setObsolete()

	def isRunning(self) -> bool:
		return self._running

	def isWorking(self) -> bool:
		return self._working

	def stop(self) -> None:
		self._stopped = True

	def run(self) -> None:
		with log_context({"instance": "config cache service"}):
			self._running = True
			logger.notice("Config cache service started")
			try:
				while not self._stopped:
					if not self._working:
						if self._syncConfigToServerRequested:
							self._syncConfigToServerRequested = False
							self._syncConfigToServer()
						elif self._syncConfigFromServerRequested:
							self._syncConfigFromServerRequested = False
							self._syncConfigFromServer()
					time.sleep(1)
			except Exception as error:
				logger.exception(error)
			logger.notice("Config cache service ended")
			self._running = False

	def syncConfig(self, force: bool = False) -> None:
		self._forceSync = bool(force)
		self._syncConfigToServerRequested = True
		self._syncConfigFromServerRequested = True

	def syncConfigToServer(self) -> None:
		self._syncConfigToServerRequested = True

	def syncConfigFromServer(self) -> None:
		self._syncConfigFromServerRequested = True

	def _syncConfigToServer(self) -> None:
		self._working = True
		eventId = None
		try:
			modifications = self._backendTracker.getModifications()
			if not modifications:
				logger.notice("Cache backend was not modified, no sync to server required")
			else:
				try:
					logger.debug("Tracked modifications: %s", modifications)
					logger.notice("Cache backend was modified, starting sync to server")
					eventId = timeline.addEvent(
						title="Config sync to server", description="Syncing config to server", category="config_sync", durationEvent=True
					)
					init_from_service(service_client=self.service_client)
					self._cacheBackend._setMasterBackend(self.service_client)
					self._cacheBackend._updateMasterFromWorkBackend(modifications)
					logger.info("Clearing modifications in tracker")
					self._backendTracker.clearModifications()
					try:
						instlog = os.path.join(config.get("global", "log_dir"), "opsi-script.log")
						if not RUNNING_ON_WINDOWS:
							# for posix, instlogs are collected in opsi-script directory
							instlog = os.path.join(config.get("global", "log_dir"), "opsi-script", "opsi-script.log")
						logger.debug("Checking if a custom logfile is given in global action_processor section")
						try:
							commandParts = config.get("action_processor", "command").split()
							if "/logfile" in commandParts:
								instlog = commandParts[commandParts.index("/logfile") + 1]
							if "-logfile" in commandParts:
								instlog = commandParts[commandParts.index("-logfile") + 1]
						except Exception:
							logger.warning("Failed to get custom logfile from action_processor command")

						if os.path.isfile(instlog):
							logger.info("Syncing instlog %s", instlog)
							with open(instlog, "r", encoding="utf-8", errors="replace") as file:
								data = file.read()

							self.service_client.log_write("instlog", data=data, objectId=config.get("global", "host_id"), append=False)  # ty: ignore[missing-attribute]
					except Exception as err:
						logger.error("Failed to sync instlog: %s", err)

					logger.notice("Config synced to server")
				except Exception as err:
					logger.exception(err)
					timeline.addEvent(
						title="Failed to sync config to server",
						description=f"Failed to sync config to server: {err}",
						category="config_sync",
						isError=True,
					)
					raise
			self._syncConfigToServerError = None
		except Exception as err:
			logger.error("Errors occurred while syncing config to server: %s", err)
			self._syncConfigToServerError = err
		if eventId:
			timeline.setEventEnd(eventId)
		self._working = False

	def _syncConfigFromServer(self) -> None:
		self._working = True
		try:
			if self._syncConfigToServerError:
				raise RuntimeError("Sync config to server failed")
			self.setObsolete()
			init_from_service(service_client=self.service_client)

			masterDepotId = config.get("depot_server", "master_depot_id")

			needSync = False
			if self._forceSync:
				logger.notice("Forced sync from server")
				needSync = True

			if not needSync:
				cachedDepotIds = []
				try:
					for depot in self._cacheBackend.host_getObjects(type="OpsiDepotserver"):
						cachedDepotIds.append(depot.id)
				except Exception as depError:
					logger.warning(depError)
				if cachedDepotIds and masterDepotId not in cachedDepotIds:
					logger.notice(
						f"Depot '{masterDepotId}' not available in cached depots: {cachedDepotIds}."
						" Probably the depot was switched after the last config sync from server. New sync required."
					)
					needSync = True

			self._cacheBackend.depotId = masterDepotId

			if not needSync:
				includeProductIds, excludeProductIds = get_include_exclude_product_ids(
					self.service_client,
					config.get("cache_service", "include_product_group_ids"),
					config.get("cache_service", "exclude_product_group_ids"),
				)

				productOnClients = [
					poc
					for poc in self.service_client.productOnClient_getObjects(  # ty: ignore[missing-attribute]
						productType="LocalbootProduct",
						clientId=config.get("global", "host_id"),
						# Exclude 'always'!
						actionRequest=["setup", "uninstall", "update", "once", "custom"],
						attributes=["actionRequest"],
						productId=includeProductIds,
					)
					if poc.productId not in excludeProductIds
				]

				logger.info("Product on clients: %s", productOnClients)
				if not productOnClients:
					logger.notice("No product action requests set on config service, no sync from server required")
				else:
					localProductOnClientsByProductId = {}
					for productOnClient in self._cacheBackend.productOnClient_getObjects(
						productType="LocalbootProduct",
						clientId=config.get("global", "host_id"),
						actionRequest=["setup", "uninstall", "update", "always", "once", "custom"],
						attributes=["actionRequest"],
					):
						localProductOnClientsByProductId[productOnClient.productId] = productOnClient

					for productOnClient in list(productOnClients):
						if productOnClient.productId not in localProductOnClientsByProductId:
							# ProductOnClient not cached
							needSync = True
							break

						if localProductOnClientsByProductId[productOnClient.productId].actionRequest != productOnClient.actionRequest:
							# ProductOnClient actionRequest changed
							needSync = True
							break

						del localProductOnClientsByProductId[productOnClient.productId]

					if not needSync and localProductOnClientsByProductId:
						# Obsolete ProductOnClients found
						needSync = True

					if needSync:
						logger.notice("Product on client configuration changed on config service, sync from server required")
					else:
						logger.notice("Product on client configuration not changed on config service, sync from server not required")

			if needSync:
				eventId = None
				try:
					self._forceSync = False
					eventId = timeline.addEvent(
						title="Config sync from server",
						description="Syncing config from server",
						category="config_sync",
						durationEvent=True,
					)
					self._cacheBackend._setMasterBackend(self.service_client)
					logger.info("Clearing modifications in tracker")
					self._backendTracker.clearModifications()
					self._cacheBackend._replicateMasterToWorkBackend()
					logger.notice("Config synced from server")
					self._state["server_version"] = str(self.service_client.server_version)
					with sync_completed_lock:
						self._state["config_cached"] = True
						state.set("config_cache_service", self._state)
						timeline.setEventEnd(eventId)
						# IDEA: only fire sync_completed if pending action requests?
						for eventGenerator in getEventGenerators(generatorClass=SyncCompletedEventGenerator):
							eventGenerator.createAndFireEvent()
				except Exception as err:
					logger.exception(err)
					timeline.addEvent(
						title="Failed to sync config from server",
						description=f"Failed to sync config from server: {err}",
						category="config_sync",
						isError=True,
					)
					if eventId:
						timeline.setEventEnd(eventId)
					self.setFaulty()
					raise
			else:
				self._state["config_cached"] = True
				state.set("config_cache_service", self._state)

		except Exception as err:
			logger.exception("Errors occurred while syncing config from server: %s", err)

		self._working = False

	@classmethod
	def delete_cache_dir(cls) -> None:
		config_cache = Path(config.get("cache_service", "storage_dir")) / "config"
		if config_cache.exists():
			shutil.rmtree(config_cache)


class ProductCacheException(Exception):
	ExceptionShortDescription = "Product cache error"

	def __init__(self, message: str, *, product_id: str | None = None) -> None:
		super().__init__(message)
		self.message = message
		self.product_id = product_id

	def __str__(self) -> str:
		if self.product_id:
			return f"{self.message} ({self.product_id})"
		return self.message

	def __repr__(self) -> str:
		return f"{self.__class__.__name__}({self!s})"


class ProductCacheInsufficientCacheSpaceException(ProductCacheException):
	ExceptionShortDescription = "Insufficient space for product cache"


class ProductCacheService(threading.Thread):
	_storage_dir: Path
	_temp_dir: Path
	_product_cache_dir: Path
	_product_cache_target_size: int
	_product_cache_max_size: int
	_min_free_disk_space: int

	def __init__(self, opsiclientd: Opsiclientd) -> None:
		threading.Thread.__init__(self, name="ProductCacheService")
		self.opsiclientd = opsiclientd

		self._updateConfig()

		self._stopped = False
		self._stop_event = threading.Event()
		self._running = False
		self._working = False
		self._pre_caching = False
		self._state: dict[str, Any] = {}
		self._cache_dir_sizes: dict[str, int] = {}
		self._cache_dir_lock = threading.RLock()
		self._cache_dir_waiters = 0
		self._cache_dir_waiters_lock = threading.Lock()
		self._pre_cache_plan: tuple[list[str], list[str]] | None = None
		self._pre_cache_interrupted = False
		self.last_errors: list[Exception] = []

		self._impersonation: NetworkImpersonation | None = None
		self._cache_products_requested = False
		self._fire_sync_completed_event = True
		self._waiting_for_transfer_slot = True

		self._max_bandwidth = 0
		self._dynamic_andwidth = True

		self._product_progress_observer: ProgressSubjectProxy | None = None
		self._overall_progress_observer: ProgressSubjectProxy | None = None

		self._depot_source: DepotSource | None = None

		# Reporting of the caching state in the cache attributes of ProductOnClient
		self._cache_status_lock = threading.Lock()
		self._cache_status_supported = False
		self._reported_cache_status: dict[str, CacheStatus] = {}
		self._action_product_ids: set[str] = set()

		self._continue_event = threading.Event()
		self._continue_event.set()
		self._pause_event_id = 0
		self._pause_on_metered = config.get("cache_service", "pause_on_metered")
		self._network_monitor: WinRTNetworkStatusMonitor | None = None

		if not self._storage_dir.exists():
			logger.notice("Creating cache service storage dir '%s'", self._storage_dir)
			self._storage_dir.mkdir(parents=True)
		if not self._temp_dir.exists():
			logger.notice("Creating cache service temp dir '%s'", self._temp_dir)
			self._temp_dir.mkdir(parents=True)
		if not self._product_cache_dir.exists():
			logger.notice("Creating cache service product cache dir '%s'", self._product_cache_dir)
			self._product_cache_dir.mkdir(parents=True)

		pcss = state.get("product_cache_service")
		if pcss:
			self._state = pcss
		self._state.setdefault("cached_products", {})
		for product_id, product_state in self._state.get("products", {}).items():
			if product_state.get("completed") and not product_state.get("failure"):
				self._state["cached_products"].setdefault(product_id, dict(product_state))

		self.update_cache_dir_sizes(force=True)

	@property
	def service_client(self) -> ServiceClient:
		return PermanentServiceConnection(self.opsiclientd).service_client

	def _updateConfig(self) -> None:
		self._storage_dir = Path(config.get("cache_service", "storage_dir"))
		self._temp_dir = self._storage_dir / "tmp"
		self._product_cache_dir = self._storage_dir / "depot"
		self._product_cache_target_size = to_int(config.get("cache_service", "product_cache_target_size"))
		self._product_cache_max_size = to_int(config.get("cache_service", "product_cache_max_size"))
		self._min_free_disk_space = to_int(config.get("cache_service", "min_free_disk_space"))
		if self._product_cache_target_size > self._product_cache_max_size:
			logger.warning(
				"Product cache target size %0.2f MB exceeds max size %0.2f MB, using max size as target",
				self._product_cache_target_size / 1_000_000,
				self._product_cache_max_size / 1_000_000,
			)
			self._product_cache_target_size = self._product_cache_max_size

	@contextmanager
	def _cache_dir_access(self) -> Generator[None]:
		"""
		Take the lock of the cache directory.

		If the lock is held by another thread, pre-caching is interrupted so that the lock becomes available soon (PC-PRE-PRIO-4).
		"""
		if not self._cache_dir_lock.acquire(blocking=False):
			with self._cache_dir_waiters_lock:
				self._cache_dir_waiters += 1
			try:
				self._cache_dir_lock.acquire()
			finally:
				with self._cache_dir_waiters_lock:
					self._cache_dir_waiters -= 1
		try:
			yield
		finally:
			self._cache_dir_lock.release()

	def _pre_caching_interrupted(self) -> bool:
		"""Pre-caching has to end if a caching run is requested, the cache directory is needed or the service stops."""
		return self._stopped or self._cache_products_requested or self._cache_dir_waiters > 0

	def update_cache_dir_sizes(self, *, product_id: str | None = None, force: bool = False) -> None:
		with self._cache_dir_access():
			if force:
				if product_id:
					self._cache_dir_sizes.pop(product_id, None)
				else:
					self._cache_dir_sizes = {}
			for product_cache_dir in self._product_cache_dir.iterdir():
				if (
					product_cache_dir.is_dir()
					and product_cache_dir.name not in self._cache_dir_sizes
					and (not product_id or product_id == product_cache_dir.name)
				):
					self._cache_dir_sizes[product_cache_dir.name] = get_directory_size(product_cache_dir)

	def get_cache_dir_size(self, product_id: str | None = None) -> int:
		self.update_cache_dir_sizes()
		with self._cache_dir_access():
			if product_id:
				return self._cache_dir_sizes.get(product_id, 0)
			return sum(self._cache_dir_sizes.values())

	def getProductCacheDir(self) -> str:
		return str(self._product_cache_dir)

	def getState(self) -> dict[str, Any]:
		_state = self._state
		_state["running"] = self.isRunning()
		_state["working"] = self.isWorking()
		_state["maxBandwidth"] = self._max_bandwidth
		_state["dynamicBandwidth"] = self._dynamic_andwidth
		return _state

	def isRunning(self) -> bool:
		return self._running

	def isWorking(self) -> bool:
		return self._working

	def isCachingActionProducts(self) -> bool:
		"""
		Whether action products are being cached, or are to be cached because a new caching run is requested.

		Pre-caching (PC-PRE-PRIO-2) is not counted, it must neither delay nor skip the caching of action products.
		"""
		return self._working and (not self._pre_caching or self._cache_products_requested)

	def isWaitingForTransferSlot(self) -> bool:
		return self._waiting_for_transfer_slot

	def stop(self) -> None:
		self._stopped = True
		self._stop_event.set()
		if self._network_monitor:
			self._network_monitor.stop()
			self._network_monitor = None

	def setMaxBandwidth(self, maxBandwidth: int) -> None:
		self._max_bandwidth = to_int(maxBandwidth)

	def setDynamicBandwidth(self, dynamicBandwidth: bool) -> None:
		self._dynamic_andwidth = to_bool(dynamicBandwidth)

	def start_caching_or_get_waiting_time(self) -> float | None:
		"""
		Starts caching products if a transfer slot is available.
		Returns None if caching started successfully.
		If no transfer slot is available, returns the suggested waiting time in seconds.
		"""
		heartbeat_thread = None
		self._waiting_for_transfer_slot = True

		depot_id = self.service_client.configState_getClientToDepotserver(clientIds=config.get("global", "host_id"))[0]["depotId"]  # ty: ignore[missing-attribute]
		try:
			try_after_seconds: float | None = None
			if hasattr(self.service_client, "depot_acquireTransferSlot"):
				heartbeat_thread = TransferSlotHeartbeat(depot_id, config.get("global", "host_id"))
				logger.notice("Acquiring transfer slot")
				response: dict[str, str | float] = heartbeat_thread.acquire()
				try_after_seconds = float(response.get("retry_after") or 0.0)
				logger.debug("depot_acquireTransferSlot produced response %s", response)
			if try_after_seconds:
				logger.notice("Transfer slot not available, server suggested waiting time of %s seconds", try_after_seconds)
				return try_after_seconds or 1.0

			if heartbeat_thread:
				logger.info("Starting transfer slot heartbeat thread")
				heartbeat_thread.start()

			self._waiting_for_transfer_slot = False
			logger.notice("Starting to cache products")
			self._cacheProducts()
			logger.info("Finished caching products")
			return None
		finally:
			if heartbeat_thread:
				logger.notice("Releasing transfer slot %s", heartbeat_thread.slot_id)
				heartbeat_thread.should_stop = True
				if heartbeat_thread.is_alive():
					logger.debug("Joining transfer slot heartbeat thread")
					heartbeat_thread.join()

	def pause_caching(self, reason: str) -> None:
		if not self._continue_event.is_set():
			# Already paused
			return
		self._continue_event.clear()
		msg = f"Product caching paused because {reason}."
		self._pause_event_id = timeline.addEvent(
			title="Product caching paused",
			description=msg,
			category="product_caching",
			durationEvent=True,
		)
		with log_context({"instance": "product cache service"}):
			logger.notice(msg)

	def resume_caching(self, reason: str) -> None:
		if self._continue_event.is_set():
			# Not paused
			return
		self._continue_event.set()
		msg = f"Product caching resumed because {reason}."
		add_event = True
		if self._pause_event_id:
			add_event = timeline.setEventEnd(self._pause_event_id) <= 0
			self._pause_event_id = 0
		if add_event:
			# Failed to end previous event (event ID missing or not found in DB), add a new one
			timeline.addEvent(
				title="Product caching resumed",
				description=msg,
				category="product_caching",
			)
		with log_context({"instance": "product cache service"}):
			logger.notice(msg)

	def _on_network_status_change(self, connected: bool, metered: bool) -> None:
		"""
		Callback for network status changes.
		Pauses or resumes product caching based on the network state.
		"""
		with log_context({"instance": "product cache service"}):
			logger.info(f"Network status changed: connected={connected}, metered={metered}")
			if not connected or metered:
				self.pause_caching(reason="the network is disconnected" if not connected else "the network is metered")
			else:
				self.resume_caching(reason="the network is connected and unmetered")

	def run(self) -> None:
		with log_context({"instance": "product cache service"}):
			self._running = True
			logger.notice("Product cache service started")
			while not self._stopped:
				wait_time: float | None = None
				if self._cache_products_requested and not self._working and self._continue_event.is_set():
					# Errors (e.g. temporary network problems) must not end the thread,
					# the request stays pending and is retried after a delay.
					try:
						init_from_service(service_client=self.service_client)
						wait_time = self.start_caching_or_get_waiting_time()
					except Exception as err:
						logger.exception("Product caching failed, retrying in %0.0f seconds: %s", PRODUCT_CACHING_RETRY_INTERVAL, err)
						wait_time = PRODUCT_CACHING_RETRY_INTERVAL
				self._stop_event.wait(wait_time or 1.0)

			logger.notice("Product cache service ended")
			self._running = False

	def clear_cache(self) -> None:
		timeline.addEvent(title="Clear product cache", description="Product cache deleted", category="product_caching")
		if self._product_cache_dir.exists():
			with self._cache_dir_access():
				for product_cache_dir in self._product_cache_dir.iterdir():
					shutil.rmtree(product_cache_dir)
				self._cache_dir_sizes = {}
				self._state["products"] = {}
				self._state["cached_products"] = {}
				self._state["products_cached"] = False
				state.set("product_cache_service", self._state)
			self._report_deleted_cache_entries(list(self._reported_cache_status))

	def cacheProducts(
		self,
		productProgressObserver: ProgressSubjectProxy | None = None,
		overallProgressObserver: ProgressSubjectProxy | None = None,
		fireSyncCompletedEvent: bool = True,
	) -> None:
		if self._pause_on_metered and RUNNING_ON_WINDOWS and not self._network_monitor:
			try:
				self._network_monitor = WinRTNetworkStatusMonitor(self._on_network_status_change)
			except Exception as err:
				logger.error("Failed to initialize network monitor: %s", err)
				self._network_monitor = None
		self._fire_sync_completed_event = fireSyncCompletedEvent
		self._cache_products_requested = True
		self._product_progress_observer = productProgressObserver
		self._overall_progress_observer = overallProgressObserver

	def _cached_product_metadata(self, product_id: str) -> dict[str, Any] | None:
		metadata = self._state["cached_products"].get(product_id)
		if not metadata:
			return None
		if "userLoginScript" not in metadata:
			product_version = metadata.get("productVersion")
			package_version = metadata.get("packageVersion")
			if not product_version or not package_version:
				return None
			try:
				products = self.service_client.product_getObjects(  # ty: ignore[missing-attribute]
					id=product_id,
					productVersion=product_version,
					packageVersion=package_version,
					attributes=["id", "productVersion", "packageVersion", "userLoginScript"],
				)
			except Exception as err:
				logger.warning("Failed to get metadata for cached product '%s': %s", product_id, err)
				return None
			product = next(
				(p for p in products if (p.id, p.productVersion, p.packageVersion) == (product_id, product_version, package_version)),
				None,
			)
			if not product:
				return None
			metadata["userLoginScript"] = product.userLoginScript
			state.set("product_cache_service", self._state)
		return metadata

	@contextmanager
	def use_cached_login_products(self, products: list[Product]) -> Generator[None]:
		with self._cache_dir_access():
			errors = []
			for product in products:
				metadata = self._cached_product_metadata(product.id)
				if not metadata or not metadata.get("completed") or metadata.get("failure"):
					errors.append(f"{product.id}: cache missing or incomplete")
					continue
				if (metadata.get("productVersion"), metadata.get("packageVersion")) != (product.productVersion, product.packageVersion):
					errors.append(f"{product.id}: cached version does not match {product.productVersion}-{product.packageVersion}")
					continue
				if metadata.get("userLoginScript") != product.userLoginScript or not product.userLoginScript:
					errors.append(f"{product.id}: cached login script does not match product metadata")
					continue
				product_dir = self._product_cache_dir / product.id
				manifest = product_dir / f"{product.id}.files"
				try:
					entries = parse_package_content_file(manifest)
					script = product.userLoginScript.replace("\\", "/")
					script_path = product_dir / script
					if not script_path.resolve().is_relative_to(self._product_cache_dir.resolve()) or not script_path.is_file():
						raise ValueError(f"login script {script!r} is missing")
					if not any(entry.filename.lower() == script.lower() for entry in entries):
						raise ValueError(f"login script {script!r} is not in the package content file")
					for entry in entries:
						path = product_dir / entry.filename
						if not path.resolve().is_relative_to(self._product_cache_dir.resolve()):
							raise ValueError(f"invalid package path {entry.filename!r}")
						if entry.type == PackageContentFileEntryType.FILE and (not path.is_file() or path.stat().st_size != entry.size):
							raise ValueError(f"missing or incomplete file {entry.filename!r}")
						if entry.type != PackageContentFileEntryType.FILE and not path.exists():
							raise ValueError(f"missing package entry {entry.filename!r}")
				except (OSError, ValueError) as err:
					errors.append(f"{product.id}: {err}")
			if errors:
				raise ProductCacheException("Login products unavailable in product cache: " + "; ".join(errors))
			yield

	def trimProductCache(self, needed_products: list[str] | None = None) -> None:
		cache_dir_size = self.get_cache_dir_size()
		needed_space_target = cache_dir_size - self._product_cache_target_size
		if needed_space_target <= 0:
			return

		logger.info(
			"Product cache dir exceeds target size of %0.2f MB, trying to free %0.2f MB",
			self._product_cache_target_size / 1_000_000,
			needed_space_target / 1_000_000,
		)
		# Entries of pre-cache products are never trimmed (PC-PRE-SPACE-1)
		protected_products = [*(needed_products or []), *self._known_pre_cache_product_ids()]
		self._freeProductCacheSpace(needed_space=needed_space_target, needed_products=protected_products, strict=False)

	def _freeProductCacheSpace(self, needed_space: int = 0, needed_products: list[str] | None = None, *, strict: bool = True) -> int:
		"""
		Free up space in the product cache directory by deleting old products.
		needed_space: The amount of space to free up in bytes.
		needed_products: A list of product IDs that should not be deleted.
		"""
		deleted_product_ids: list[str] = []
		try:
			return self._delete_cache_entries(needed_space, needed_products, strict=strict, deleted_product_ids=deleted_product_ids)
		finally:
			self._report_deleted_cache_entries(deleted_product_ids)

	def _delete_cache_entries(
		self, needed_space: int, needed_products: list[str] | None, *, strict: bool, deleted_product_ids: list[str]
	) -> int:
		"""Delete cache entries, oldest first. The IDs of the deleted products are appended to deleted_product_ids."""
		needed_space = to_int(needed_space)
		if needed_space <= 0:
			return 0
		needed_products = to_product_id_list(needed_products or [])
		needed_base_products = [product_id.split("--")[0] for product_id in needed_products]
		self.update_cache_dir_sizes()
		cache_dir_size = self.get_cache_dir_size()

		with self._cache_dir_access():

			@dataclass
			class DeletableProduct:
				product_id: str
				size: int
				mtime: float = 0.0
				login_script: bool = False
				pre_cache: bool = False

			pre_cache_base_product_ids = {product_id.split("--")[0] for product_id in self._known_pre_cache_product_ids()}
			deletable_products: list[DeletableProduct] = []
			for product_cache_dir in self._product_cache_dir.iterdir():
				product_id = product_cache_dir.name
				base_product_id = product_id.split("--")[0]
				if base_product_id in needed_base_products:
					logger.trace("Product '%s' is needed, skipping", product_id)
					continue
				login_script = False
				if state.get("smart_cache_active", False):
					metadata = self._cached_product_metadata(product_id)
					if metadata is None or "userLoginScript" not in metadata:
						logger.warning("Cannot determine login-script priority for cached product '%s', keeping it", product_id)
						continue
					login_script = bool(metadata["userLoginScript"])

				deletable_product = DeletableProduct(
					product_id=product_id,
					size=self._cache_dir_sizes.get(product_id, 0),
					login_script=login_script,
					pre_cache=base_product_id in pre_cache_base_product_ids,
				)
				package_content_file = product_cache_dir / f"{product_id}.files"
				if package_content_file.exists():
					deletable_product.mtime = package_content_file.stat().st_mtime

				deletable_products.append(deletable_product)

			deletable_space = sum(p.size for p in deletable_products)
			info = (
				f"Needed products: {needed_products}\n"
				f"Needed space: {(needed_space / 1_000_000):0.2f} MB\n"
				f"Deleteable products: {[p.product_id for p in deletable_products]}\n"
				f"Deleteable space: {(deletable_space / 1_000_000):0.2f} MB\n"
				f"Current product cache size: {(cache_dir_size / 1_000_000):0.2f} MB\n"
				f"Max product cache size: {(self._product_cache_max_size / 1_000_000):0.0f} MB"
			)
			logger.info("Product cache space info:\n%s", info)
			if deletable_space < needed_space:
				if strict:
					raise ProductCacheInsufficientCacheSpaceException(f"Failed to free enough product cache space:\n{info}")
				needed_space = deletable_space

			if needed_space <= 0:
				logger.notice("No product cache space can be freed")
				return 0

			# Pre-cache entries are deleted last (PC-PRE-SPACE-2), then login products, oldest first
			deletable_products.sort(key=lambda p: (p.pre_cache, p.login_script, p.mtime))

			freed_space = 0
			while freed_space < needed_space:
				logger.info("Freed %0.2f MB, need %0.2f MB of product cache space", freed_space / 1_000_000, needed_space / 1_000_000)
				if not deletable_products:
					if strict:
						raise ProductCacheInsufficientCacheSpaceException(
							"Failed to free enough product cache space: No more products which can be deleted"
						)
					break

				delete_product = deletable_products.pop(0)
				delete_dir = self._product_cache_dir / delete_product.product_id
				if delete_dir.exists():
					logger.notice("Deleting product cache directory '%s' (%0.2f MB)", delete_dir, delete_product.size / 1_000_000)
					shutil.rmtree(delete_dir)
				else:
					logger.warning("Product cache directory '%s' does not exist", delete_dir)
				self._cache_dir_sizes.pop(delete_product.product_id, None)
				deleted_product_ids.append(delete_product.product_id)
				freed_space += delete_product.size
				self._state.get("products", {}).pop(delete_product.product_id, None)
				self._state["cached_products"].pop(delete_product.product_id, None)
				state.set("product_cache_service", self._state)

		logger.notice("%0.2f MB of product cache freed", freed_space / 1_000_000)
		return freed_space

	def _pre_caching_enabled(self) -> bool:
		"""Pre-cache requests are handled in SmartCache mode if the config server supports the cache attributes (PC-PRE-ACT-1)."""
		return bool(state.get("smart_cache_active", False)) and self._cache_status_supported

	def _known_login_cache_product_ids(self) -> set[str]:
		return set(self._state.get("login_cache_product_ids", []))

	def _known_pre_cache_product_ids(self) -> set[str]:
		"""
		The products handled as pre-cache products as of the last caching run, available without a connection to the server.

		These are the products with a pending pre-cache request and the installed login products (PC-LOGIN-CACHE-2).
		"""
		return set(self._state.get("pre_cache_product_ids", [])) | self._known_login_cache_product_ids()

	def _set_known_product_ids(self, key: str, product_ids: Iterable[str]) -> None:
		sorted_product_ids = sorted(set(product_ids))
		if self._state.get(key, []) != sorted_product_ids:
			self._state[key] = sorted_product_ids
			state.set("product_cache_service", self._state)

	def _set_known_pre_cache_product_ids(self, product_ids: Iterable[str]) -> None:
		"""Remember the products with a pending pre-cache request."""
		self._set_known_product_ids("pre_cache_product_ids", product_ids)

	def _set_known_login_cache_product_ids(self, product_ids: Iterable[str]) -> None:
		"""Remember the installed login products."""
		self._set_known_product_ids("login_cache_product_ids", product_ids)

	def _get_mshotfix_package(self, product_on_depot_ids: Collection[str]) -> str | None:
		"""Determine the mshotfix package for the system, if it is available on the depot."""
		package = get_mshotfix_package_name()
		logger.info("Determined system specific mshotfix package: %s", package)
		if package and package in product_on_depot_ids:
			logger.info("Requested to cache product mshotfix => additionaly caching system specific mshotfix product: %s", package)
			return package
		logger.error("Did not find release-specific mshotfix package")
		return None

	def _get_pending_cache_requests(self, include_product_ids: list[str] | None = None) -> list[ProductOnClient]:
		return self.service_client.productOnClient_getObjects(  # ty: ignore[missing-attribute]
			attributes=["cacheRequest", "installationStatus", "productVersion", "packageVersion"],
			productType="LocalbootProduct",
			clientId=config.get("global", "host_id"),
			cacheRequest="cache",
			productId=include_product_ids or [],
		)

	def _reset_fulfilled_cache_requests(
		self, requests: list[ProductOnClient], depot_versions: dict[str, tuple[str, str]]
	) -> list[ProductOnClient]:
		"""
		Reset the requests of products that are installed in the version of the master depot (PC-PRE-REQ-3).

		Errors are logged, a request that cannot be reset stays pending. Returns the requests that are still pending.
		"""
		pending: list[ProductOnClient] = []
		for request in requests:
			if request.installationStatus != "installed" or depot_versions.get(request.productId) != (
				request.productVersion,
				request.packageVersion,
			):
				pending.append(request)
				continue
			logger.info("Pre-cache request of product '%s' is fulfilled, resetting it", request.productId)
			try:
				self.service_client.productOnClient_updateObjects(  # ty: ignore[missing-attribute]
					[
						ProductOnClient(
							productId=request.productId,
							productType="LocalbootProduct",
							clientId=config.get("global", "host_id"),
							cacheRequest="none",
						)
					]
				)
			except Exception as err:
				logger.warning("Failed to reset the pre-cache request of product '%s': %s", request.productId, err)
				pending.append(request)
		return pending

	def reset_fulfilled_cache_requests(self, product_ids: Collection[str]) -> None:
		"""Reset the pre-cache requests of the products whose actions were processed by an event, if they are fulfilled (PC-PRE-REQ-3)."""
		if not product_ids:
			return
		try:
			if not (state.get("smart_cache_active", False) and self.service_client.cache_attributes_available):
				return
			requests = self._get_pending_cache_requests(list(product_ids))
			if not requests:
				return
			product_on_depots = self.service_client.productOnDepot_getObjects(  # ty: ignore[missing-attribute]
				depotId=config.get("depot_server", "master_depot_id"), productId=[request.productId for request in requests]
			)
			depot_versions = {pod.productId: (pod.productVersion, pod.packageVersion) for pod in product_on_depots}
			pending_product_ids = {request.productId for request in self._reset_fulfilled_cache_requests(requests, depot_versions)}
			reset_product_ids = {request.productId for request in requests} - pending_product_ids
			self._set_known_pre_cache_product_ids(set(self._state.get("pre_cache_product_ids", [])) - reset_product_ids)
		except Exception as err:
			logger.warning("Failed to reset fulfilled pre-cache requests: %s", err)

	def _get_installed_login_product_ids(
		self, include_product_ids: list[str], exclude_product_ids: list[str], depot_versions: dict[str, tuple[str, str]]
	) -> list[str]:
		"""
		Get the login products that are installed on the client and available on the master depot (PC-LOGIN-CACHE-1).

		The version on the master depot is cached, not the installed version.
		"""
		login_product_ids = sorted(
			{
				product.id
				for product in self.service_client.product_getObjects(  # ty: ignore[missing-attribute]
					attributes=["id", "productVersion", "packageVersion", "userLoginScript"],
					type="LocalbootProduct",
					userLoginScript="*.*",
				)
				if product.userLoginScript
				and depot_versions.get(product.id) == (product.productVersion, product.packageVersion)
				and product.id not in exclude_product_ids
				and (not include_product_ids or product.id in include_product_ids)
			}
		)
		if not login_product_ids:
			return []
		return sorted(
			poc.productId
			for poc in self.service_client.productOnClient_getObjects(  # ty: ignore[missing-attribute]
				attributes=["productId"],
				productType="LocalbootProduct",
				clientId=config.get("global", "host_id"),
				installationStatus="installed",
				productId=login_product_ids,
			)
		)

	def _select_pre_cache_products(
		self, include_product_ids: list[str], exclude_product_ids: list[str], product_on_depots: Iterable[ProductOnDepot]
	) -> list[str]:
		"""
		Select the products with a pending pre-cache request and the installed login products that are to be cached in this run.

		Products with a request that are not available on the master depot are reported as failed.
		The selected products are remembered, their cache entries are protected from trimming.
		"""
		if not self._pre_caching_enabled():
			self._set_known_pre_cache_product_ids(())
			self._set_known_login_cache_product_ids(())
			return []

		depot_versions = {pod.productId: (pod.productVersion, pod.packageVersion) for pod in product_on_depots}
		try:
			login_product_ids = self._get_installed_login_product_ids(include_product_ids, exclude_product_ids, depot_versions)
			self._set_known_login_cache_product_ids(login_product_ids)
		except Exception as err:
			logger.warning("Failed to determine the installed login products: %s", err)
			login_product_ids = [product_id for product_id in self._known_login_cache_product_ids() if product_id in depot_versions]
		logger.info("Installed login products to cache: %s", login_product_ids)

		requests = [
			request for request in self._get_pending_cache_requests(include_product_ids) if request.productId not in exclude_product_ids
		]
		pending_product_ids = sorted(request.productId for request in requests)

		product_ids: list[str] = []
		for product_id in pending_product_ids:
			if product_id in depot_versions:
				product_ids.append(product_id)
				continue
			logger.error(
				"Pre-cache product '%s' not found on configured depot '%s'", product_id, config.get("depot_server", "master_depot_id")
			)
			self._setProductCacheState(product_id, "failure", "Product not found on configured depot.")

		if "mshotfix" in product_ids:
			mshotfix_package = self._get_mshotfix_package(depot_versions)
			if mshotfix_package and mshotfix_package not in product_ids:
				product_ids.append(mshotfix_package)
				pending_product_ids.append(mshotfix_package)

		self._set_known_pre_cache_product_ids(pending_product_ids)
		return [*product_ids, *(product_id for product_id in login_product_ids if product_id not in product_ids)]

	def _cache_pre_cache_products(self, product_ids: list[str], needed_products: list[str]) -> bool:
		"""
		Cache the pre-cache products.

		A failure is reported for the product and does not affect the result of the run (PC-PRE-RUN-1).
		Returns True if pre-caching was interrupted (PC-PRE-PRIO-3, PC-PRE-PRIO-4).
		"""
		if not product_ids:
			return False
		self._pre_caching = True
		p_list = ", ".join(product_ids)
		logger.notice("Pre-caching products: %s", p_list)
		event_id = timeline.addEvent(
			title="Pre-cache products", description=f"Pre-caching products: {p_list}", category="product_caching", durationEvent=True
		)
		try:
			for product_id in product_ids:
				if self._pre_caching_interrupted():
					return True
				if self._pre_cache_product_is_current(product_id):
					continue
				try:
					for attempt in Retry(CACHING_RETRY_CONFIG):
						with attempt:
							self._cacheProduct(product_id, needed_products, pre_cache=True)
				except SynchronizationCancelled:
					logger.notice("Pre-caching interrupted")
					return True
				except Exception as err:
					logger.warning("Failed to pre-cache product '%s': %s", product_id, err)
					try:
						self._setProductCacheState(product_id, "failure", str(err))
					except Exception as err2:
						logger.exception(err2)
			return False
		finally:
			timeline.setEventEnd(event_id)
			self._pre_caching = False

	def _cacheProducts(self) -> None:
		"""
		Run caching of the products.

		If caching is requested while pre-caching is in progress, the run starts over with the action products and keeps
		the transfer slot. If the cache directory is needed, pre-caching is resumed afterwards.
		"""
		self._working = True
		try:
			self._run_caching()
			while not self._stopped:
				if self._cache_products_requested:
					logger.notice("Caching requested while pre-caching, caching action products first")
					self._run_caching()
				elif self._pre_cache_interrupted and self._pre_cache_plan:
					logger.info("Resuming pre-caching")
					self._pre_caching = True
					self._stop_event.wait(1.0)
					self._pre_cache_interrupted = self._cache_pre_cache_products(*self._pre_cache_plan)
				else:
					break
		finally:
			self._pre_caching = False
			self._working = False
			if self._depot_source:
				self._depot_source.close()
				self._depot_source = None

	def _run_caching(self) -> None:
		self._updateConfig()
		self._pre_caching = False
		self._pre_cache_plan = None
		self._pre_cache_interrupted = False
		# Requests that arrive from now on start another run
		self._cache_products_requested = False
		self._state["products_cached"] = False
		self._state["products"] = {}
		state.set("product_cache_service", self._state)
		eventId = None
		productIds: list[str] = []
		pre_cache_product_ids: list[str] = []

		try:
			self._init_cache_status_reporting()
			includeProductIds, excludeProductIds = get_include_exclude_product_ids(
				self.service_client,
				config.get("cache_service", "include_product_group_ids"),
				config.get("cache_service", "exclude_product_group_ids"),
			)

			productOnClients = [
				poc
				for poc in self.service_client.productOnClient_getObjects(  # ty: ignore[missing-attribute]
					productType="LocalbootProduct",
					clientId=config.get("global", "host_id"),
					actionRequest=["setup", "uninstall", "update", "always", "once", "custom"],
					attributes=["actionRequest"],
					productId=includeProductIds,
				)
				if poc.productId not in excludeProductIds
			]

			self._action_product_ids = {productOnClient.productId for productOnClient in productOnClients}
			for productOnClient in productOnClients:
				if productOnClient.productId not in productIds:
					productIds.append(productOnClient.productId)

			productIds += add_products_from_setup_after_install(productIds, self.service_client)
			masterDepotId = config.get("depot_server", "master_depot_id")
			preChachingEnabled = self._pre_caching_enabled()

			if productIds or preChachingEnabled:
				logger.info("Caching run started with productIds: %s, preCachingEnabled: %s", productIds, preChachingEnabled)
				# Get all productOnDepots!
				productOnDepots = self.service_client.productOnDepot_getObjects(depotId=masterDepotId)  # ty: ignore[missing-attribute]
				productOnDepotIds = [productOnDepot.productId for productOnDepot in productOnDepots]
				logger.debug("Product ids on depot %s: %s", masterDepotId, productOnDepotIds)
				pre_cache_product_ids = self._select_pre_cache_products(includeProductIds, excludeProductIds, productOnDepots)
				logger.info("Selected pre-cache product ids: %s", pre_cache_product_ids)
			else:
				logger.info("No products to cache and preCaching is disabled.")
				self._set_known_pre_cache_product_ids(())
				self._set_known_login_cache_product_ids(())

			if not productIds:
				logger.notice("No product action request set => no products to cache")
				self._reset_cache_status({*self._action_product_ids, *self._known_pre_cache_product_ids()})
			else:
				errorProductIds = []
				for productOnClient in productOnClients:
					if productOnClient.productId not in productOnDepotIds:
						logger.error(
							"Requested product: '%s' not found on configured depot: '%s', please check your configuration, setting product to failed.",
							productOnClient.productId,
							masterDepotId,
						)
						self._setProductCacheState(productOnClient.productId, "failure", "Product not found on configured depot.")
						errorProductIds.append(productOnClient.productId)

				if config.action_processor_name not in productIds:
					productIds.append(config.action_processor_name)

				if "mshotfix" in productIds:
					additional_mshotfix_package = self._get_mshotfix_package(productOnDepotIds)
					if additional_mshotfix_package and additional_mshotfix_package not in productIds:
						productIds.append(additional_mshotfix_package)

				for errorProductId in errorProductIds:
					logger.error("ProductId: '%s' will not be cached", errorProductId)
				productIds = [productId for productId in productIds if productId not in errorProductIds]
				self._reset_cache_status({*productIds, *self._action_product_ids, *self._known_pre_cache_product_ids()})

				if not productIds:
					logger.notice("No products left to cache.")
				elif len(productIds) == 1 and productIds[0] == config.action_processor_name:
					logger.notice("Only the action processor product has an action set, nothing to cache.")
				else:
					p_list = ", ".join(productIds)
					logger.notice("Caching products: %s", p_list)
					eventId = timeline.addEvent(
						title="Cache products", description=f"Caching products: {p_list}", category="product_caching", durationEvent=True
					)

					self.last_errors = []
					for productId in productIds:
						try:
							for attempt in Retry(CACHING_RETRY_CONFIG):
								with attempt:
									self._cacheProduct(productId, productIds)
						except Exception as err:
							if isinstance(err, ProductCacheInsufficientCacheSpaceException):
								err.product_id = productId

							logger.info("Failed to cache product '%s': %s", productId, err)
							self.last_errors.append(err)
							try:
								self._setProductCacheState(productId, "failure", str(err))
							except Exception as err2:
								logger.exception(err2)
								self.last_errors.append(err2)

							if isinstance(err, ProductCacheInsufficientCacheSpaceException):
								break

					if self.last_errors:
						e_list = "\n".join(str(exc) for exc in self.last_errors)
						logger.error("Errors occurred while caching products %s:\n%s", p_list, e_list)
						timeline.addEvent(
							title="Failed to cache products",
							description=f"Errors occurred while caching products {p_list}: {e_list}",
							category="product_caching",
							isError=True,
						)
					else:
						logger.notice("All products cached: %s", p_list)
						with sync_completed_lock:
							self._state["products_cached"] = True
							state.set("product_cache_service", self._state)

							if self._fire_sync_completed_event:
								for eventGenerator in getEventGenerators(generatorClass=SyncCompletedEventGenerator):
									eventGenerator.createAndFireEvent()
		except Exception as err:
			logger.exception("Failed to cache products: %s", err)
			timeline.addEvent(
				title="Failed to cache products", description=f"Failed to cache products: {err}", category="product_caching", isError=True
			)

		if eventId:
			timeline.setEventEnd(eventId)

		self._pre_cache_plan = (
			[product_id for product_id in pre_cache_product_ids if product_id not in productIds],
			[*productIds, config.action_processor_name, *self._known_pre_cache_product_ids()],
		)
		self._pre_cache_interrupted = self._cache_pre_cache_products(*self._pre_cache_plan)

	def _init_cache_status_reporting(self) -> None:
		"""
		Determine whether the config server supports the cache attributes and read the caching state it knows.

		If it does not, the caching state is reported in actionProgress.
		"""
		self._action_product_ids = set()
		with self._cache_status_lock:
			self._reported_cache_status = {}
			self._cache_status_supported = bool(self.service_client.cache_attributes_available)
			if not self._cache_status_supported:
				logger.info("The config server does not support the cache attributes, reporting the caching state in actionProgress")
				return

			for product_on_client in self.service_client.productOnClient_getObjects(  # ty: ignore[missing-attribute]
				attributes=["cacheStatus", "cacheVersion", "cacheInfo"],
				productType="LocalbootProduct",
				clientId=config.get("global", "host_id"),
				cacheStatus=[CacheStatusValue.CACHING, CacheStatusValue.CACHED, CacheStatusValue.FAILED],
			):
				self._reported_cache_status[product_on_client.productId] = CacheStatus(
					CacheStatusValue(product_on_client.cacheStatus), product_on_client.cacheVersion, product_on_client.cacheInfo or ""
				)

	def _report_cache_status(self, product_id: str, status: CacheStatusValue, *, version: str | None = None, info: str = "") -> None:
		"""
		Report the caching state of a product, if it differs from the state that was reported last.

		The status, the version and the info are written in one update.
		The info is only used for failures, the version is not used for the status none.
		"""
		with self._cache_status_lock:
			reported = self._reported_cache_status.get(product_id)
			if status == CacheStatusValue.NONE:
				version = None
			elif version is None and reported:
				# E.g. caching failed before the version was determined
				version = reported.version
			if status != CacheStatusValue.FAILED:
				info = ""
			elif len(info) > 255:
				info = f"{info[:254]}…"

			new_status = CacheStatus(status, version, info)
			if (reported or CacheStatus(CacheStatusValue.NONE)) == new_status:
				return

			attributes: dict[str, Any] = {"cacheStatus": status.value, "cacheInfo": info}
			if version:
				attributes["cacheVersion"] = version
			if status == CacheStatusValue.FAILED and product_id in self._action_product_ids:
				attributes["actionResult"] = "failed"
			self.service_client.productOnClient_updateObjects(  # ty: ignore[missing-attribute]
				[
					ProductOnClient(
						productId=product_id,
						productType="LocalbootProduct",
						clientId=config.get("global", "host_id"),
						**attributes,
					)
				]
			)
			if status == CacheStatusValue.NONE:
				self._reported_cache_status.pop(product_id, None)
			else:
				self._reported_cache_status[product_id] = new_status

	def _report_cache_state_change(self, product_id: str, key: str, value: Any) -> None:
		"""Report the caching state that results from a change of the state of a product."""
		product_state = self._state["products"].get(product_id, {})
		version = None
		if product_state.get("productVersion") and product_state.get("packageVersion"):
			version = f"{product_state['productVersion']}-{product_state['packageVersion']}"

		# The start is reported when the version is known and files have to be downloaded
		if key == "completed" and value:
			self._report_cache_status(product_id, CacheStatusValue.CACHED, version=version)
		elif key == "failure" and value is not None:
			self._report_cache_status(product_id, CacheStatusValue.FAILED, version=version, info=str(value))

	def _report_caching(self, product_id: str, version: str) -> None:
		"""Report that a product is being cached, if the config server supports the cache attributes."""
		if self._cache_status_supported:
			self._report_cache_status(product_id, CacheStatusValue.CACHING, version=version)

	def _has_complete_cache_entry(self, product_id: str) -> bool:
		metadata = self._state["cached_products"].get(product_id)
		return bool(
			metadata and metadata.get("completed") and not metadata.get("failure") and (self._product_cache_dir / product_id).is_dir()
		)

	def _reset_cache_status(self, wanted_product_ids: Collection[str]) -> None:
		"""
		Reset the reported caching state of all products that are no longer to be cached.

		A product that is reported as cached keeps this state as long as its complete cache entry exists (PC-STAT-4).
		Errors are logged, they must not prevent the caching of products.
		"""
		with self._cache_status_lock:
			unwanted_product_ids = [
				product_id
				for product_id, reported in self._reported_cache_status.items()
				if product_id not in wanted_product_ids
				and not (reported.status == CacheStatusValue.CACHED and self._has_complete_cache_entry(product_id))
			]
		for product_id in unwanted_product_ids:
			try:
				self._report_cache_status(product_id, CacheStatusValue.NONE)
			except Exception as err:
				logger.warning("Failed to reset the caching state of product '%s': %s", product_id, err)

	def _report_deleted_cache_entries(self, product_ids: Iterable[str]) -> None:
		"""
		Reset the reported caching state of products whose cache entry has been deleted.

		Errors are logged. The next caching run corrects the state if the config server cannot be reached.
		"""
		if not self._cache_status_supported:
			return
		for product_id in product_ids:
			if product_id not in self._reported_cache_status:
				continue
			try:
				self._report_cache_status(product_id, CacheStatusValue.NONE)
			except Exception as err:
				logger.warning("Failed to reset the caching state of product '%s': %s", product_id, err)

	def _setProductCacheState(self, productId: str, key: str, value: Any, updateProductOnClient: bool = True) -> None:
		if "products" not in self._state:
			self._state["products"] = {}
		if productId not in self._state["products"]:
			self._state["products"][productId] = {}

		self._state["products"][productId][key] = value
		if key == "failure" and value is not None:
			self._state["products"][productId]["completed"] = None
		state.set("product_cache_service", self._state)
		if not updateProductOnClient:
			return

		if self._cache_status_supported:
			self._report_cache_state_change(productId, key, value)
			return

		actionProgress = None
		actionResult = None

		if key == "started":
			actionProgress = "caching"
		elif key == "completed":
			actionProgress = "cached"
		elif key == "failure" and value is not None:
			actionProgress = f"Cache failure: {value}"
			if len(actionProgress) > 250:
				actionProgress = f"{actionProgress[:249]}…"
			actionResult = "failed"

		if actionProgress:
			self.service_client.productOnClient_updateObjects(  # ty: ignore[missing-attribute]
				[
					ProductOnClient(
						productId=productId,
						productType="LocalbootProduct",
						clientId=config.get("global", "host_id"),
						actionProgress=actionProgress,
						actionResult=actionResult,
					)
				]
			)

	def _get_depot_source(self, productId: str) -> DepotSource:
		config.selectDepotserver(configService=self.service_client, mode="sync", event=None, productIds=[productId])
		depot_url = config.get("depot_server", "url")
		if not depot_url:
			raise RuntimeError("Cannot cache product files: depot_server.url undefined")

		url = urlparse(depot_url)
		if url.scheme == "file":
			path = url.path
			if RUNNING_ON_WINDOWS and url.netloc and url.netloc.lower() != "localhost":
				if re.match(r"^[a-zA-Z]:", url.netloc):
					# Non-standard url like file://C:\path, urlparse puts the path into netloc
					path = f"{url.netloc}{url.path}"
				else:
					# UNC path: file://server/share/dir
					path = f"//{url.netloc}{url.path}"
			return LocalDepotSource(url2pathname(unquote(path)))
		if str(url.scheme).startswith("webdav"):
			scheme = "https" if url.scheme.endswith("s") else "http"
			hostname = f"[{url.hostname}]" if ":" in (url.hostname or "") else url.hostname
			port = url.port or (443 if scheme == "https" else 80)
			return WebDAVDepotSource(get_service_client(f"{scheme}://{hostname}:{port}"), url.path)

		if self._impersonation:
			try:
				self._impersonation.end()
			except Exception as err:
				logger.warning(err)

		(depotServerUsername, depotServerPassword) = config.getDepotserverCredentials(configService=self.service_client)
		mount = True
		if RUNNING_ON_WINDOWS:
			self._impersonation = NetworkImpersonation(username=depotServerUsername, password=depotServerPassword)
			self._impersonation.start()
			mount = False
		mount_point = None
		if RUNNING_ON_DARWIN:
			mount_point = (
				Path(config.get("depot_server", "drive")).parent
				/ f".cifs-mount.{generate_secret(5, alphabet=SecretAlphabet.ASCII_LETTERS)}"
			)
		self._depot_source = open_cifs_depot_source(
			depot_url, username=depotServerUsername, password=depotServerPassword, mount=mount, mount_point=mount_point
		)
		return self._depot_source

	def _rename_product_cache_dir(self, product_id: str, new_product_id: str) -> None:
		if product_id == new_product_id:
			return

		with self._cache_dir_lock:
			product_cache_dir = self._product_cache_dir / product_id
			if not product_cache_dir.exists():
				raise ProductCacheException(f"Product cache dir '{product_cache_dir}' does not exist")

			new_product_cache_dir = self._product_cache_dir / new_product_id
			if new_product_cache_dir.exists():
				logger.info("Product cache dir '%s' already exists, deleting it before rename", new_product_cache_dir)
				shutil.rmtree(new_product_cache_dir)
			self._state["cached_products"].pop(product_id, None)
			self._state["cached_products"].pop(new_product_id, None)
			state.set("product_cache_service", self._state)

			logger.info("Renaming product cache dir '%s' to '%s'", product_cache_dir, new_product_cache_dir)
			product_cache_dir.rename(new_product_cache_dir)
			self._cache_dir_sizes[new_product_id] = self._cache_dir_sizes.pop(product_id, 0)

	def _cacheProduct(self, productId: str, neededProducts: list[str], *, pre_cache: bool = False) -> None:
		with self._cache_dir_lock:
			self._cacheProductLocked(productId, neededProducts, pre_cache=pre_cache)

	def _cacheProductLocked(self, productId: str, neededProducts: list[str], *, pre_cache: bool = False) -> None:
		self._state["cached_products"].pop(productId, None)
		if productId in self._state.get("products", {}):
			self._state["products"][productId]["completed"] = None
		state.set("product_cache_service", self._state)
		logger.notice(
			"Caching product '%s' (max bandwidth: %s, dynamic bandwidth: %s)", productId, self._max_bandwidth, self._dynamic_andwidth
		)
		self._setProductCacheState(productId, "started", time.time())
		self._setProductCacheState(productId, "completed", None, updateProductOnClient=False)
		self._setProductCacheState(productId, "failure", None, updateProductOnClient=False)

		event_id = None
		depot_source = None
		exception = None
		try:
			depot_source = self._get_depot_source(productId)
			masterDepotId = config.get("depot_server", "master_depot_id")
			if not masterDepotId:
				raise ValueError("Cannot cache product files: depot_server.master_depot_id undefined")

			productOnDepots = self.service_client.productOnDepot_getObjects(depotId=masterDepotId, productId=productId)  # ty: ignore[missing-attribute]
			if not productOnDepots:
				raise RuntimeError(f"Product '{productId}' not found on depot '{masterDepotId}'")
			product_version = f"{productOnDepots[0].productVersion}-{productOnDepots[0].packageVersion}"
			products = self.service_client.product_getObjects(  # ty: ignore[missing-attribute]
				attributes=["id", "productVersion", "packageVersion", "name", "userLoginScript"],
				id=productId,
				productVersion=productOnDepots[0].productVersion,
				packageVersion=productOnDepots[0].packageVersion,
			)
			if not products:
				raise RuntimeError(f"Product '{productId}' ({product_version}) not found")
			self._setProductCacheState(productId, "productVersion", products[0].productVersion, updateProductOnClient=False)
			self._setProductCacheState(productId, "packageVersion", products[0].packageVersion, updateProductOnClient=False)
			self._setProductCacheState(productId, "name", products[0].name, updateProductOnClient=False)
			# If the product is already reported as cached in this version, the report is postponed until files have to be downloaded
			reported = self._reported_cache_status.get(productId)
			if not (reported and reported.status == CacheStatusValue.CACHED and reported.version == product_version):
				self._report_caching(productId, product_version)

			# 7zip--rfc156094_24.09-1.opsi
			base_product_id = productId.split("--")[0]
			cur_product_cache_dir: Path | None = None
			similar_product_cache_dir: Path | None = None
			for product_cache_dir in self._product_cache_dir.iterdir():
				if product_cache_dir.name == productId:
					logger.debug("Found product cache dir: %s", product_cache_dir)
					cur_product_cache_dir = product_cache_dir
					# Exact match found, no need to continue
					break
				elif product_cache_dir.name.startswith(f"{base_product_id}--"):
					logger.debug("Found similar product cache dir: %s", product_cache_dir)
					similar_product_cache_dir = product_cache_dir

			if not cur_product_cache_dir:
				with self._cache_dir_lock:
					cur_product_cache_dir = self._product_cache_dir / productId
					self._cache_dir_sizes[productId] = 0
				if similar_product_cache_dir:
					logger.info("Using similar product cache dir: %s", similar_product_cache_dir)
					self._rename_product_cache_dir(similar_product_cache_dir.name, productId)

			assert cur_product_cache_dir
			if not cur_product_cache_dir.exists():
				with self._cache_dir_lock:
					cur_product_cache_dir.mkdir(parents=True)

			package_content_file = f"{productId}/{productId}.files"
			local_package_content_file = os.path.join(self._product_cache_dir, productId, f"{productId}.files")
			depot_source.download(package_content_file, local_package_content_file)
			product_size = 0
			file_count = 0
			for entry in parse_package_content_file(Path(local_package_content_file)):
				if entry.type == PackageContentFileEntryType.FILE:
					file_count += 1
					product_size += entry.size

			logger.info("Product '%s' contains %d files with a total size of %0.2f MB", productId, file_count, product_size / 1_000_000)

			total_cache_dir_size = self.get_cache_dir_size()
			product_cache_dir_size = self.get_cache_dir_size(productId)
			additional_size = product_size - product_cache_dir_size
			new_total_cache_dir_size = total_cache_dir_size + additional_size
			disk_free_space = get_disk_space_usage(self._product_cache_dir).available
			new_disk_free_space = disk_free_space - additional_size

			logger.info(
				"Product cache info:\n"
				"  Needed products: %s\n"
				"  Product to cache: %s\n"
				"  Product size: %0.2f MB\n"
				"  Current product cache dir size: %0.2f MB\n"
				"  Current total cache dir size: %0.2f MB\n"
				"  Current free disk space: %0.2f MB\n"
				"  New total cache dir size: %0.2f MB\n"
				"  New free disk space: %0.2f MB\n"
				"  Target product cache size: %0.2f MB\n"
				"  Max product cache size: %0.2f MB\n"
				"  Min free disk space: %0.2f MB\n",
				neededProducts,
				productId,
				product_size / 1_000_000,
				product_cache_dir_size / 1_000_000,
				total_cache_dir_size / 1_000_000,
				disk_free_space / 1_000_000,
				new_total_cache_dir_size / 1_000_000,
				new_disk_free_space / 1_000_000,
				self._product_cache_target_size / 1_000_000,
				self._product_cache_max_size / 1_000_000,
				self._min_free_disk_space / 1_000_000,
			)

			needed_space_disk = self._min_free_disk_space - new_disk_free_space
			if needed_space_disk > 0:
				logger.info(
					"Free disk space will be below %0.2f MB, need to free %0.2f MB",
					self._min_free_disk_space / 1_000_000,
					needed_space_disk / 1_000_000,
				)

			needed_space_cache = new_total_cache_dir_size - self._product_cache_max_size
			if needed_space_cache > 0:
				logger.info(
					"Product cache dir will exceed max size of %0.2f MB, need to free %0.2f MB",
					self._product_cache_max_size / 1_000_000,
					needed_space_cache / 1_000_000,
				)

			needed_space = max(needed_space_disk, needed_space_cache)
			if needed_space > 0:
				self._freeProductCacheSpace(needed_space=needed_space, needed_products=neededProducts)

			event_id = timeline.addEvent(
				title=f"Cache product {productId} {product_version}",
				description=(
					f"Caching product '{productId}' ({product_version}) of size {(float(product_size) / (1000 * 1000)):0.2f} MB\n"
					f"max bandwidth: {self._max_bandwidth}, dynamic bandwidth: {self._dynamic_andwidth}"
				),
				category="product_caching",
				durationEvent=True,
			)

			productSynchronizer = DepotToLocalDirectorySynchronizer(
				sourceDepot=depot_source,
				destinationDirectory=str(self._product_cache_dir),
				productIds=[productId],
				maxBandwidth=self._max_bandwidth,
				dynamicBandwidth=self._dynamic_andwidth,
				continue_event=self._continue_event,
				download_started=lambda: self._report_caching(productId, product_version),
				should_cancel=self._pre_caching_interrupted if pre_cache else None,
			)
			productSynchronizer.synchronize(
				productProgressObserver=self._product_progress_observer, overallProgressObserver=self._overall_progress_observer
			)
			logger.notice("Product '%s' (%s) cached", productId, product_version)
			self._setProductCacheState(productId, "completed", time.time())
			self._state["cached_products"][productId] = {
				"productVersion": products[0].productVersion,
				"packageVersion": products[0].packageVersion,
				"userLoginScript": products[0].userLoginScript,
				"contentHash": get_content_file_hash(Path(local_package_content_file)),
				"completed": time.time(),
			}
			state.set("product_cache_service", self._state)
			self.update_cache_dir_sizes(product_id=productId, force=True)
		except SynchronizationCancelled as err:
			logger.notice("Caching of product '%s' interrupted, downloaded files are kept", productId)
			exception = err
		except Exception as err:
			logger.exception("Failed to cache product %s: %s", productId, err)
			exception = err
			timeline.addEvent(
				title=f"Failed to cache product {productId}",
				description=f"Failed to cache product '{productId}': {err}",
				category="product_caching",
				isError=True,
			)

		if event_id:
			timeline.setEventEnd(event_id)

		self._release_depot_source(depot_source)

		if exception is not None:
			raise exception
		logger.info("Finished _cacheProduct for product '%s'", productId)

	def _release_depot_source(self, depot_source: DepotSource | None) -> None:
		if depot_source:
			try:
				depot_source.close()
				logger.info("Closed depot source")
			except Exception as err:
				logger.warning("Failed to close depot source: %s", err)

		if self._impersonation:
			try:
				self._impersonation.end()
			except Exception as err:
				logger.warning(err)

	def _pre_cache_product_is_current(self, product_id: str) -> bool:
		"""
		Check if the pre-cache product is cached in the version and with the content of the master depot (PC-PRE-VAL-2).

		The content file of the depot is compared with the content file that was recorded
		when caching completed, because the content file in the cache entry is replaced before a download succeeded (PC-PRE-VAL-3).
		If anything is unclear, the product is not current and cached again.
		"""
		try:
			reported = self._reported_cache_status.get(product_id)
			metadata = self._state["cached_products"].get(product_id)
			product_dir = self._product_cache_dir / product_id
			if (
				not reported
				or reported.status != CacheStatusValue.CACHED
				or not metadata
				or not metadata.get("completed")
				or not metadata.get("contentHash")
				or not (product_dir / f"{product_id}.files").is_file()
			):
				return False

			depot_id = config.get("depot_server", "master_depot_id")
			product_on_depots = self.service_client.productOnDepot_getObjects(depotId=depot_id, productId=product_id)  # ty: ignore[missing-attribute]
			if not product_on_depots:
				return False
			depot_version = f"{product_on_depots[0].productVersion}-{product_on_depots[0].packageVersion}"
			cached_version = f"{metadata.get('productVersion')}-{metadata.get('packageVersion')}"
			if depot_version != cached_version or reported.version != depot_version:
				logger.info("Pre-cache product '%s' is cached in version %s, the depot has %s", product_id, cached_version, depot_version)
				return False

			depot_source = None
			try:
				depot_source = self._get_depot_source(product_id)
				with TempDir(base_dir=self._temp_dir) as temp_dir:
					content_file = temp_dir / f"{product_id}.files"
					depot_source.download(f"{product_id}/{product_id}.files", str(content_file), continue_event=self._continue_event)
					depot_hash = get_content_file_hash(content_file)
			finally:
				self._release_depot_source(depot_source)
			if depot_hash != metadata["contentHash"]:
				logger.info("The content of pre-cache product '%s' has changed on the depot", product_id)
				return False
		except Exception as err:
			logger.warning("Failed to check if pre-cache product '%s' is current: %s", product_id, err)
			return False
		logger.info("Pre-cache product '%s' is current", product_id)
		return True
