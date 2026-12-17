# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Processing of events.
"""

from __future__ import annotations

import datetime
import filecmp
import os
import re
import shutil
import sys
import tempfile
import threading
import time
from dataclasses import dataclass
from ipaddress import IPv6Address, ip_address
from pathlib import Path
from typing import TYPE_CHECKING, Literal
from urllib.parse import urlparse

import psutil
from opsi.crypt.ssl import read_certs_from_file
from opsi.logging import LOG_INFO, get_logger, log_context, logging_config
from opsi.opsi.service.model.object import Product, ProductOnClient
from opsi.opsi.service.model.type import Architecture, to_int, to_string, to_string_list, to_string_lower
from opsi.process import Process, ProcessError, run_command, run_script
from opsi.system.environment import chdir
from opsi.system.network import mount_network_share, unmount_network_share
from opsi.system.session import lock_session, logoff_session

from opsiclientd import __version__
from opsiclientd.Config import Config
from opsiclientd.Events.SyncCompleted import SyncCompletedEvent
from opsiclientd.Events.Utilities.Generators import reconfigureEventGenerators
from opsiclientd.Exceptions import CanceledByUserError, ConfigurationError
from opsiclientd.impersonation import NetworkImpersonation
from opsiclientd.Localization import _
from opsiclientd.Message import ChoiceSubject, MessageSubject, MessageSubjectProxy, ProgressSubjectProxy
from opsiclientd.notification_server import NotificationServer
from opsiclientd.OpsiService import PermanentServiceConnection, ServiceClient
from opsiclientd.State import State
from opsiclientd.SystemCheck import RUNNING_ON_DARWIN, RUNNING_ON_LINUX, RUNNING_ON_MACOS, RUNNING_ON_WINDOWS
from opsiclientd.Timeline import Timeline
from opsiclientd.utils import (
	get_architecture_from_dos_binary,
	get_architecture_from_elf_binary,
	get_architecture_from_mach_binary,
	get_include_exclude_product_ids,
	get_version_from_dos_binary,
	get_version_from_elf_binary,
	get_version_from_mach_binary,
	set_registry_value,
)

if TYPE_CHECKING:
	from opsiclientd.Events.Basic import Event
	from opsiclientd.Opsiclientd import Opsiclientd


logger = get_logger()
config = Config()
state = State()
timeline = Timeline()
CACHE_SERVICE_URL = "https://127.0.0.1:4441/rpc"


@dataclass
class ProductInfo:
	id: str
	productVersion: str
	packageVersion: str
	name: str


class EventProcessingCanceled(Exception):
	pass


class EventProcessingThread(threading.Thread):
	def __init__(self, opsiclientd: Opsiclientd, event: Event) -> None:
		super().__init__(name="EventProcessingThread")

		self.opsiclientd = opsiclientd
		self.event = event

		self.running = False
		self.actionCancelled = False
		self.waitCancelled = False
		self._is_cancelable = False
		self._should_cancel = False

		self.shutdownCancelled = False
		self.shutdownWaitCancelled = False

		self._notificationServer: NotificationServer | None = None

		self._depotShareMounted = False
		self._depotShareImpersonation = None

		self._statusSubject = MessageSubject("status")
		self._messageSubject = MessageSubject("message")
		self._serviceUrlSubject = MessageSubject("configServiceUrl")
		self._clientIdSubject = MessageSubject("clientId")
		self._actionProcessorInfoSubject = MessageSubject("actionProcessorInfo")
		self._opsiclientdInfoSubject = MessageSubject("opsiclientdInfo")
		self._detailSubjectProxy = MessageSubjectProxy("detail")
		self._currentProgressSubjectProxy = ProgressSubjectProxy("currentProgress", fireAlways=False)
		self._overallProgressSubjectProxy = ProgressSubjectProxy("overallProgress", fireAlways=False)
		self._choiceSubject = None
		self._notificationServerShouldStop = False

		self._statusSubject.setMessage(_("Processing event %s") % self.event.eventConfig.getName())
		self._clientIdSubject.setMessage(config.get("global", "host_id"))
		self._opsiclientdInfoSubject.setMessage(f"opsiclientd {__version__}")
		self._actionProcessorInfoSubject.setMessage("")

		self._shutdownWarningRepetitionTime = self.event.eventConfig.shutdownWarningRepetitionTime
		self._shutdownWarningTime = self.event.eventConfig.shutdownWarningTime

		self.isLoginEvent = bool(self.event.eventConfig.actionType == "login")
		if self.isLoginEvent:
			logger.info("Event is user login event")

	@property
	def permanent_service_connection(self) -> PermanentServiceConnection:
		return PermanentServiceConnection(self.opsiclientd)

	@property
	def service_client(self) -> ServiceClient:
		return self.permanent_service_connection.service_client

	def _cancelable_sleep(self, secs: int) -> bool:
		"""
		Wait for the given number of seconds.
		The running event can be canceled in the meantime.
		Returns whether the number of seconds to wait corresponds
		to the actual time elapsed (no standby / wakeup occured).
		"""
		start = time.monotonic()
		while True:
			seconds_remaining = secs - (time.monotonic() - start)
			if seconds_remaining <= -60:
				# Time jump possibly caused by standby
				return False
			if seconds_remaining <= 0:
				return True
			if self._is_cancelable and self._should_cancel:
				raise EventProcessingCanceled()
			time.sleep(1)

	def is_cancelable(self) -> bool:
		return self._is_cancelable

	def _set_cancelable(self, cancelable: bool) -> None:
		assert self.opsiclientd
		if cancelable:
			with self.opsiclientd.eventLock:
				self._is_cancelable = True
				if self._should_cancel:
					raise EventProcessingCanceled()
		else:
			while not self.opsiclientd.eventLock.acquire():
				self._cancelable_sleep(1)
			try:
				self._is_cancelable = False
			finally:
				self.opsiclientd.eventLock.release()

	def stop(self) -> None:
		self.cancel()

	def should_cancel(self) -> bool:
		return self._should_cancel

	# use no_lock only if you have already acquired the lock
	def cancel(self, no_lock: bool = False) -> None:
		if no_lock:
			if not self._is_cancelable:
				raise RuntimeError("Event processing currently not cancelable")
			self._should_cancel = True
		else:
			assert self.opsiclientd
			with self.opsiclientd.eventLock:
				if not self._is_cancelable:
					raise RuntimeError("Event processing currently not cancelable")
				self._should_cancel = True

	def getSessionId(self, *, allow_greeter_session: bool = True) -> str | None:
		return self.opsiclientd.getSessionId(
			username=str(self.event.eventInfo["User"]) if self.isLoginEvent else None,
			allow_greeter_session=allow_greeter_session,
		)

	def setStatusMessage(self, message: str) -> None:
		logger.debug("Setting status message to: %s", message)
		self._statusSubject.setMessage(message)

	@property
	def notificationServerPort(self) -> int | None:
		if not self._notificationServer:
			return None
		return self._notificationServer.port

	def startNotificationServer(self) -> None:
		logger.notice("Starting notification server")

		try:
			self._notificationServerShouldStop = False
			start_delay = config.get("notification_server", "start_delay") or 0
			if start_delay and start_delay > 0:
				logger.notice("Starting control server with delay of %d seconds", start_delay)
				for _sd_sec in range(start_delay):
					if self._notificationServerShouldStop:
						return
					time.sleep(1)

			self._notificationServer = NotificationServer(
				address=config.get("notification_server", "interface"),
				start_port=to_int(config.get("notification_server", "start_port")),
				subjects=[
					self._statusSubject,
					self._messageSubject,
					self._serviceUrlSubject,
					self._clientIdSubject,
					self._actionProcessorInfoSubject,
					self._opsiclientdInfoSubject,
					self._detailSubjectProxy,
					self._currentProgressSubjectProxy,
					self._overallProgressSubjectProxy,
				],
			)
			with log_context({"instance": "notification server"}):
				self._notificationServer.start_and_wait(timeout=30)
				logger.notice("Notification server started (listening on port %d)", self.notificationServerPort)
		except Exception as err:
			logger.error("Failed to start notification server: %s", err)
			raise RuntimeError(f"Failed to start notification server: {err}") from err

	def _stopNotificationServer(self) -> None:
		try:
			logger.info("Stopping notification server")
			self._notificationServerShouldStop = True
			if self._notificationServer:
				self._notificationServer.stop()
		except Exception as err:
			logger.exception(err)

	def stopNotificationServer(self) -> None:
		if not self._notificationServer:
			return
		threading.Thread(target=self._stopNotificationServer, name="stopNotificationServer").start()

	def getConfigFromService(self) -> None:
		"""Get settings from service"""
		logger.notice("Getting config from service")
		try:
			assert self.opsiclientd
			if not self.service_client.connected:
				logger.warning("Cannot get config from service: not connected")
				return

			current_config_service_url = config.get("config_service", "url")
			current_permanent_connection = config.get("config_service", "permanent_connection")

			self.setStatusMessage(_("Getting config from service"))
			config.getFromService(self.service_client)
			config.updateConfigFile(force=True)
			self.setStatusMessage(_("Got config from service"))
			logger.notice("Reconfiguring event generators")
			reconfigureEventGenerators()

			if (
				config.get("config_service", "url") != current_config_service_url
				or config.get("config_service", "permanent_connection") != current_permanent_connection
			):
				self.opsiclientd.stop_permanent_service_connection()
				self.opsiclientd.start_permanent_service_connection()
				if self.event.eventConfig.useCachedConfig:
					# The restart dropped the temporary client for the local cache service
					self.permanent_service_connection.set_temporary_service_url(CACHE_SERVICE_URL)

		except Exception as err:
			logger.error("Failed to get config from service: %s", err)
			raise

	def writeLogToService(self) -> None:
		logger.notice("Writing log to service")
		try:
			if not self.service_client.connected:
				logger.warning("Cannot write log to service: not connected")
				return

			self.setStatusMessage(_("Writing log to service"))

			data = ""
			size = os.path.getsize(config.get("global", "log_file"))
			with open(config.get("global", "log_file"), "rb") as file:
				max_size = 5_000_000
				try:
					max_size = int(float(config.get("global", "max_log_transfer_size")) * 1_000_000)
				except ValueError as err:
					logger.exception(err)
				if max_size and size > max_size:
					file.seek(size - max_size)
					# Read to next newline character
					file.readline()
				data = file.read().decode("utf-8", errors="replace").replace("\ufffd", "?")

			data += "-------------------- submitted part of log file ends here, see the rest of log file on client --------------------\n"
			# Do not log jsonrpc request
			if config.get("global", "log_level") > LOG_INFO:
				logging_config(file_level=LOG_INFO)
			try:
				self.service_client.log_write("clientconnect", data=data, objectId=config.get("global", "host_id"), append=False)  # ty: ignore[missing-attribute]
			finally:
				logging_config(file_level=config.get("global", "log_level"))
		except Exception as err:
			logger.exception("Failed to write log to service: %s", err)
			raise

	def startNotifierApplication(
		self,
		command: str,
		notifierId: Literal["block_login", "popup", "motd", "action", "shutdown", "shutdown_select", "event", "userlogin"],
		sessionId: str | None = None,
		desktop: str | None = None,
	) -> Process | None:
		if sessionId is None:
			sessionId = self.getSessionId()
			if sessionId is None:
				logger.error("Failed to start notifier application: no active session found")
				return None

		logger.notice("Starting notifier application in session '%s' on desktop '%s'", sessionId, desktop)
		try:
			assert self.opsiclientd
			command, _elevation_required = self.opsiclientd.getNotifierCommand(
				command=command, notifier_id=notifierId, port=self.notificationServerPort, desktop=desktop
			)
			process = self.opsiclientd.runCommandInSession(session_id=sessionId, command=command, session_desktop=desktop, wait=False)
			if process:
				logger.debug("Started notifier with pid %s", process.pid)
			return process
		except Exception as err:
			logger.error("Failed to start notifier application '%s': %s", command, err)
		return None

	def setActionProcessorInfo(self) -> None:
		action_processor_filename = config.get("action_processor", "filename")
		action_processor_local_dir = config.get("action_processor", "local_dir")
		action_processor_local_file = os.path.join(action_processor_local_dir, action_processor_filename)
		name = os.path.basename(action_processor_local_file).replace(".exe", "")
		version = "?"
		architectures: list[Architecture] = []
		if RUNNING_ON_WINDOWS:
			get_version, get_architecture = get_version_from_dos_binary, get_architecture_from_dos_binary
		elif RUNNING_ON_LINUX:
			get_version, get_architecture = get_version_from_elf_binary, get_architecture_from_elf_binary
		elif RUNNING_ON_MACOS:
			get_version, get_architecture = get_version_from_mach_binary, get_architecture_from_mach_binary
		else:
			get_version = get_architecture = None
		if get_version and get_architecture:
			try:
				version = get_version(action_processor_local_file)
			except ValueError as err:
				logger.error(err)
			try:
				architectures = get_architecture(action_processor_local_file)
			except (ValueError, OSError) as err:
				logger.debug("Failed to get architecture of '%s': %s", action_processor_local_file, err)
		architecture = ", ".join(architectures)
		logger.notice("Action processor name '%s', version '%s', architecture '%s'", name, version, architecture or None)
		if architecture:
			version = f"{version} ({architecture})"
		self._actionProcessorInfoSubject.setMessage(f"{name} {version}")

	def mountDepotShare(self) -> None:
		if self._depotShareMounted:
			logger.debug("Depot share already mounted")
			return
		if not config.get("depot_server", "url"):
			raise RuntimeError("Cannot mount depot share, depot_server.url undefined")
		if config.get("depot_server", "url").split("/")[2] in ("127.0.0.1", "localhost", "::1"):
			logger.notice("No need to mount depot share %s, working on local depot cache", config.get("depot_server", "url"))
			return

		logger.notice("Mounting depot share %s", config.get("depot_server", "url"))
		self.setStatusMessage(_("Mounting depot share %s") % config.get("depot_server", "url"))

		(mount_username, mount_password) = config.getDepotserverCredentials(configService=self.service_client)
		read_only = False
		dir_mode = None
		file_mode = None
		ca_certs = None

		if RUNNING_ON_WINDOWS:
			url = urlparse(config.get("depot_server", "url"))
			try:
				if url.scheme in ("smb", "cifs"):
					set_registry_value(
						f"SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Internet Settings\\ZoneMap\\Domains\\{url.hostname}",
						"file",
						1,
					)
				elif url.scheme in ("webdavs", "https"):
					set_registry_value(
						f"SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\Internet Settings\\ZoneMap\\Domains\\{url.hostname}@SSL@{url.port}",
						"file",
						1,
					)
					set_registry_value(
						"SYSTEM\\CurrentControlSet\\Services\\WebClient\\Parameters",
						"FileSizeLimitInBytes",
						0xFFFFFFFF,
					)
				logger.info("Added depot '%s' to trusted domains", url.hostname)
			except Exception as err:
				logger.error("Failed to add depot to trusted domains: %s", err)

		elif RUNNING_ON_LINUX or RUNNING_ON_DARWIN:
			read_only = True
			if RUNNING_ON_LINUX:
				dir_mode = 0o700
				file_mode = 0o700
				ca_certs = read_certs_from_file(config.ca_cert_file)

		depot_server_url = config.get("depot_server", "url")
		depot_url_parsed = urlparse(depot_server_url)
		if RUNNING_ON_WINDOWS:
			try:
				if isinstance(ip_address(depot_url_parsed.hostname), IPv6Address):
					depot_server_url = (
						depot_server_url.replace(
							depot_url_parsed.hostname,
							f"{depot_url_parsed.hostname.replace(':', '-')}.ipv6-literal.net",
						)
						.replace("[", "")
						.replace("]", "")
					)
					logger.notice("Using windows workaround to mount depot %s", depot_server_url)
			except ValueError as error:
				logger.info("Not an IP address '%s', using %s for depot mount: %s", depot_url_parsed.hostname, depot_server_url, error)
		if RUNNING_ON_WINDOWS and depot_url_parsed.scheme in ("smb", "cifs"):
			logger.info("Impersonating network account '%s'", mount_username)
			self._depotShareImpersonation = NetworkImpersonation(username=mount_username, password=mount_password)
			try:
				self._depotShareImpersonation.start()
			except Exception:
				self._depotShareImpersonation = None
				raise
		try:
			mount_network_share(
				url=depot_server_url,
				mount_point=config.getDepotDrive(),
				username=mount_username,
				password=mount_password,
				read_only=read_only,
				dir_mode=dir_mode,
				file_mode=file_mode,
				ca_certs=ca_certs,
			)
		except Exception as err:
			logger.error("Failed to mount depot share: %s", err)
			if self._depotShareImpersonation:
				try:
					self._depotShareImpersonation.end()
				except Exception as impersonation_error:
					logger.warning("Failed to end depot share impersonation: %s", impersonation_error)
				finally:
					self._depotShareImpersonation = None
			if RUNNING_ON_WINDOWS and "1219" in str(err):
				# Multiple connections to a server or shared resource by the same user
				logger.debug("Trying to list existing network connections")
				try:
					process = run_command(["net", "use"], timeout=30)
					logger.notice("net use output:\n%s", process.get_output_text())
				except Exception as err2:
					logger.warning("Failed to list network connections: %s", err2)
			raise

		self._depotShareMounted = True

	def umountDepotShare(self) -> None:
		if not self._depotShareMounted:
			logger.debug("Depot share not mounted")
			return
		try:
			logger.notice("Unmounting depot share")
			unmount_network_share(config.getDepotDrive())
		except Exception as err:
			logger.warning(err)
		finally:
			self._depotShareMounted = False
			if self._depotShareImpersonation:
				try:
					self._depotShareImpersonation.end()
				except Exception as err:
					logger.warning("Failed to end depot share impersonation: %s", err)
				finally:
					self._depotShareImpersonation = None

	def updateActionProcessor(self) -> None:
		logger.notice("Updating action processor")
		self.setStatusMessage(_("Updating action processor"))

		try:
			assert self.opsiclientd
			assert self.service_client
			url = urlparse(config.get("depot_server", "url"))
			actionProcessorCommonDir = None
			from_cache = url.hostname.lower() in ("127.0.0.1", "localhost", "::1")
			depot_drive = "" if from_cache else config.getDepotDrive()
			if not from_cache and RUNNING_ON_WINDOWS:
				depot_drive += os.sep

			def get_remote_dir(architecture: Architecture) -> str:
				dirname = config.get_action_processor_remote_dir(architecture)
				if not from_cache:
					return os.path.join(depot_drive, dirname)
				dirname.lstrip(os.sep)
				dirname.lstrip("install" + os.sep)
				dirname.lstrip(os.sep)
				if self.isLoginEvent and state.get("smart_cache_active", False):
					dirname = dirname.replace("\\", "/").lstrip("/").removeprefix("install/")
				assert self.opsiclientd
				return os.path.join(self.opsiclientd.getCacheService().getProductCacheDir(), dirname)

			if from_cache:
				commonname = config.get("action_processor", "remote_common_dir")
				commonname.lstrip(os.sep)
				commonname.lstrip("install" + os.sep)
				commonname.lstrip(os.sep)
				if self.isLoginEvent and state.get("smart_cache_active", False):
					commonname = commonname.replace("\\", "/").lstrip("/").removeprefix("install/")
				actionProcessorCommonDir = os.path.join(self.opsiclientd.getCacheService().getProductCacheDir(), commonname)
			else:
				commonname = config.get("action_processor", "remote_common_dir")
				commonname.lstrip(os.sep)
				actionProcessorCommonDir = os.path.join(depot_drive, commonname)

			architecture = config.action_processor_architecture
			default_architecture = config.default_action_processor_architecture
			actionProcessorRemoteDir = get_remote_dir(architecture)
			if architecture != default_architecture and not os.path.isdir(actionProcessorRemoteDir):
				logger.warning(
					"Directory '%s' of opsi-script %s not found, falling back to %s",
					actionProcessorRemoteDir,
					architecture,
					default_architecture,
				)
				architecture = default_architecture
				actionProcessorRemoteDir = get_remote_dir(architecture)
			logger.notice(
				"Updating action processor (%s) from %s '%s' (common dir '%s')",
				architecture,
				"local cache" if from_cache else "depot dir",
				actionProcessorRemoteDir,
				actionProcessorCommonDir,
			)

			actionProcessorFilename = config.get("action_processor", "filename")
			actionProcessorLocalDir = config.get("action_processor", "local_dir")
			assert actionProcessorFilename
			assert actionProcessorLocalDir
			actionProcessorLocalFile = os.path.join(actionProcessorLocalDir, actionProcessorFilename)
			actionProcessorRemoteFile = os.path.join(actionProcessorRemoteDir, actionProcessorFilename)

			productVersion = None
			packageVersion = None
			for productOnDepot in self.service_client.productOnDepot_getIdents(  # ty: ignore[missing-attribute]
				productType="LocalbootProduct",
				productId=config.action_processor_name,
				depotId=config.get("depot_server", "depot_id"),
				returnType="dict",
			):
				productVersion = productOnDepot["productVersion"]
				packageVersion = productOnDepot["packageVersion"]

			if not os.path.exists(actionProcessorLocalFile):
				logger.notice("Action processor needs update because file '%s' not found", actionProcessorLocalFile)
			elif abs(os.stat(actionProcessorLocalFile).st_mtime - os.stat(actionProcessorRemoteFile).st_mtime) > 10:
				logger.notice("Action processor needs update because modification time difference is more than 10 seconds")
			elif not filecmp.cmp(actionProcessorLocalFile, actionProcessorRemoteFile):
				logger.notice("Action processor needs update because file changed")
			else:
				logger.notice("Local action processor exists and seems to be up to date")
				if self.event.eventConfig.useCachedProducts:
					self.service_client.productOnClient_updateObjects(  # ty: ignore[missing-attribute]
						[
							ProductOnClient(
								productId=config.action_processor_name,
								productType="LocalbootProduct",
								productVersion=productVersion,
								packageVersion=packageVersion,
								clientId=config.get("global", "host_id"),
								installationStatus="installed",
								actionProgress="",
							)
						]
					)
				return actionProcessorLocalFile

			if RUNNING_ON_WINDOWS:
				logger.info("Checking if action processor files are in use")
				for proc in psutil.process_iter():
					try:
						full_path = proc.exe()
						if full_path and not os.path.relpath(full_path, actionProcessorLocalDir).startswith(".."):
							raise RuntimeError(f"Action processor files are in use by process '{full_path}''")
					except (PermissionError, psutil.AccessDenied, ValueError):
						pass

			# Update files
			if "opsi-script" in actionProcessorLocalDir:
				self.updateActionProcessorUnified(actionProcessorRemoteDir, actionProcessorCommonDir)
			else:
				self.updateActionProcessorOld(actionProcessorRemoteDir)
			logger.notice("Local action processor successfully updated")

			self.service_client.productOnClient_updateObjects(  # ty: ignore[missing-attribute]
				[
					ProductOnClient(
						productId=config.action_processor_name,
						productType="LocalbootProduct",
						productVersion=productVersion,
						packageVersion=packageVersion,
						clientId=config.get("global", "host_id"),
						installationStatus="installed",
						actionProgress="",
						actionResult="successful",
					)
				]
			)
			try:
				self.setActionProcessorInfo()
			except Exception as err:
				logger.error("Failed to set action processor info: %s", err)

		except Exception as err:
			logger.exception("Failed to update action processor: %s", err)
			if self.isLoginEvent and state.get("smart_cache_active", False):
				raise

	def updateActionProcessorUnified(self, actionProcessorRemoteDir: str, actionProcessorCommonDir: str) -> None:
		actionProcessorFilename = config.get("action_processor", "filename")
		actionProcessorLocalDir = config.get("action_processor", "local_dir")
		actionProcessorLocalTmpDir = actionProcessorLocalDir + ".tmp"
		actionProcessorLocalFile = os.path.join(actionProcessorLocalDir, actionProcessorFilename)

		logger.notice("Start copying the action processor files")
		if os.path.exists(actionProcessorLocalTmpDir):
			logger.info("Deleting dir '%s'", actionProcessorLocalTmpDir)
			shutil.rmtree(actionProcessorLocalTmpDir)
		logger.info("Copying from '%s' to '%s'", actionProcessorRemoteDir, actionProcessorLocalTmpDir)

		def copy2_check_size(src: str | Path, dst: str | Path) -> None:
			logger.debug("Copying '%s' to '%s'", src, dst)
			shutil.copy2(src, dst)
			src_size = os.stat(src).st_size
			dst_size = os.stat(dst).st_size
			logger.debug("Copy of '%s' to '%s' done, sizes: %d, %d", src, dst, src_size, dst_size)
			if src_size != dst_size:
				raise RuntimeError(f"Copy of '{src}' to '{dst}' failed, sizes do not match: {src_size} != {dst_size}")

		shutil.copytree(actionProcessorRemoteDir, actionProcessorLocalTmpDir, copy_function=copy2_check_size)
		if RUNNING_ON_LINUX or RUNNING_ON_WINDOWS:
			for common in os.listdir(actionProcessorCommonDir):
				source = os.path.join(actionProcessorCommonDir, common)
				if os.path.isdir(source):
					shutil.copytree(source, os.path.join(actionProcessorLocalTmpDir, common), copy_function=copy2_check_size)
				else:
					copy2_check_size(source, os.path.join(actionProcessorLocalTmpDir, common))
		if RUNNING_ON_WINDOWS and (
			# saving current opsi-script skin (set during opsi-client-agent setup with optional corporate identity)
			os.path.exists(os.path.join(actionProcessorLocalDir, "skin")) and os.listdir(os.path.join(actionProcessorLocalDir, "skin"))
		):
			if os.path.exists(os.path.join(actionProcessorLocalTmpDir, "skin")):
				shutil.rmtree(os.path.join(actionProcessorLocalTmpDir, "skin"))
			shutil.move(os.path.join(actionProcessorLocalDir, "skin"), os.path.join(actionProcessorLocalTmpDir, "skin"))

		if not os.path.exists(os.path.join(actionProcessorLocalTmpDir, actionProcessorFilename)):
			raise RuntimeError(f"File '{os.path.join(actionProcessorLocalTmpDir, actionProcessorFilename)}' does not exist after copy")

		if os.path.exists(actionProcessorLocalDir):
			logger.info("Deleting dir '%s'", actionProcessorLocalDir)
			shutil.rmtree(actionProcessorLocalDir)

		logger.info("Moving dir '%s' to '%s'", actionProcessorLocalTmpDir, actionProcessorLocalDir)
		shutil.move(actionProcessorLocalTmpDir, actionProcessorLocalDir)

		if RUNNING_ON_WINDOWS:
			logger.notice("Setting permissions for opsi-script")
			opsi_script_dir = actionProcessorLocalDir.replace("\\\\", "\\")
			run_command(["icacls", opsi_script_dir, "/q", "/c", "/t", "/reset"])
			run_command(["icacls", opsi_script_dir, "/grant", "*S-1-5-32-545:(OI)(CI)RX"])
		else:
			if RUNNING_ON_LINUX:
				symlink = os.path.join("/usr/bin", actionProcessorFilename.split("/")[-1])
			if RUNNING_ON_DARWIN:
				symlink = os.path.join("/usr/local/bin", actionProcessorFilename.split("/")[-1])
			logger.info("Making symlink '%s' to '%s'", symlink, actionProcessorLocalFile)
			if os.path.exists(symlink):
				if not os.path.islink(symlink):
					logger.warning("replacing binary '%s' with symlink to %s", symlink, actionProcessorLocalFile)
				os.remove(symlink)
			os.symlink(actionProcessorLocalFile, symlink)

			logger.info("Setting Permissions for actionProcessorLocalDir '%s'", actionProcessorLocalDir)
			os.chmod(symlink, 0o755)
			os.chmod(actionProcessorLocalDir, 0o755)
			for root, dirs, files in os.walk(actionProcessorLocalDir):
				for filename in files:
					os.chmod(os.path.join(root, filename), 0o755)
				for subdir in dirs:
					os.chmod(os.path.join(root, subdir), 0o755)

	def updateActionProcessorOld(self, actionProcessorRemoteDir: str) -> None:
		if not RUNNING_ON_WINDOWS and not RUNNING_ON_LINUX:
			logger.error("Update of action processor without installed opsi-script package not implemented on this os")
			return

		actionProcessorFilename = config.get("action_processor", "filename")
		actionProcessorLocalDir = config.get("action_processor", "local_dir")
		actionProcessorLocalTmpDir = actionProcessorLocalDir + ".tmp"

		logger.notice("Start copying the action processor files")
		if RUNNING_ON_WINDOWS:
			if os.path.exists(actionProcessorLocalTmpDir):
				logger.info("Deleting dir '%s'", actionProcessorLocalTmpDir)
				shutil.rmtree(actionProcessorLocalTmpDir)
			logger.info("Copying from '%s' to '%s'", actionProcessorRemoteDir, actionProcessorLocalTmpDir)
			shutil.copytree(actionProcessorRemoteDir, actionProcessorLocalTmpDir)

			if not os.path.exists(os.path.join(actionProcessorLocalTmpDir, actionProcessorFilename)):
				raise RuntimeError(f"File '{os.path.join(actionProcessorLocalTmpDir, actionProcessorFilename)}' does not exist after copy")

			if os.path.exists(actionProcessorLocalDir):
				logger.info("Deleting dir '%s'", actionProcessorLocalDir)
				shutil.rmtree(actionProcessorLocalDir)

			logger.info("Moving dir '%s' to '%s'", actionProcessorLocalTmpDir, actionProcessorLocalDir)
			shutil.move(actionProcessorLocalTmpDir, actionProcessorLocalDir)

			logger.notice("Trying to set the right permissions for opsi-winst")
			setaclcmd = os.path.join(config.get("global", "base_dir"), "utilities", "setacl.exe")
			winstdir = actionProcessorLocalDir.replace("\\\\", "\\")
			cmd = [
				setaclcmd,
				"-on",
				winstdir,
				"-ot",
				"file",
				"-actn",
				"ace",
				"-ace",
				"n:S-1-5-32-544;p:full;s:y",
				"-ace",
				"n:S-1-5-32-545;p:read_ex;s:y",
				"-actn",
				"clear",
				"-clr",
				"dacl,sacl",
				"-actn",
				"rstchldrn",
				"-rst",
				"dacl,sacl",
			]
			run_command(cmd)
		elif RUNNING_ON_LINUX:
			logger.info("Copying from '%s' to '%s'", actionProcessorRemoteDir, actionProcessorLocalDir)
			for fn in os.listdir(actionProcessorRemoteDir):
				if os.path.isfile(os.path.join(actionProcessorRemoteDir, fn)):
					shutil.copy2(os.path.join(actionProcessorRemoteDir, fn), os.path.join(actionProcessorLocalDir, fn))
				else:
					logger.warning(
						"Skipping '%s' while updating action processor because it is not a file", os.path.join(actionProcessorRemoteDir, fn)
					)

	def processUserLoginActions(self) -> None:
		self.setStatusMessage(_("Processing login actions"))
		try:
			if not self.service_client:
				raise RuntimeError("Not connected to config service")

			productsByIdAndVersion: dict[str, dict[str, dict[str, Product]]] = {}
			for product in self.service_client.product_getObjects(type="LocalbootProduct", userLoginScript="*.*"):  # ty: ignore[missing-attribute]
				if product.id not in productsByIdAndVersion:
					productsByIdAndVersion[product.id] = {}
				if product.productVersion not in productsByIdAndVersion[product.id]:
					productsByIdAndVersion[product.id][product.productVersion] = {}
				productsByIdAndVersion[product.id][product.productVersion][product.packageVersion] = product

			if not productsByIdAndVersion:
				logger.notice("No user login script found, nothing to do")
				return

			clientToDepotservers = self.service_client.configState_getClientToDepotserver(clientIds=config.get("global", "host_id"))  # ty: ignore[missing-attribute]
			if not clientToDepotservers:
				raise RuntimeError(f"Failed to get depotserver for client '{config.get('global', 'host_id')}'")
			depotId = clientToDepotservers[0]["depotId"]

			dd = config.getDepotDrive()
			if RUNNING_ON_WINDOWS:
				dd += os.sep
			productDir = os.path.join(dd, "install")

			userLoginScripts = []
			productInfo: list[ProductInfo] = []
			login_products: list[Product] = []
			for productOnDepot in self.service_client.productOnDepot_getIdents(  # ty: ignore[missing-attribute]
				productType="LocalbootProduct", depotId=depotId, returnType="dict"
			):
				product = (
					productsByIdAndVersion.get(productOnDepot["productId"], {})
					.get(productOnDepot["productVersion"], {})
					.get(productOnDepot["packageVersion"])
				)
				if not product or not product.userLoginScript:
					continue

				logger.info(
					"User login script '%s' found for product %s_%s-%s",
					product.userLoginScript,
					product.id,
					product.productVersion,
					product.packageVersion,
				)
				userLoginScripts.append(os.path.join(productDir, product.userLoginScript))
				productInfo.append(ProductInfo(product.id, product.productVersion, product.packageVersion, product.name or ""))
				login_products.append(product)

			if not userLoginScripts:
				logger.notice("No user login script found, nothing to do")
				return

			logger.notice("User login scripts found, executing")
			user = self.event.eventInfo.get("User")
			if not user:
				raise RuntimeError("User not found in event info")
			# Be sure to escape backslashes in the username
			user = re.sub(r"\\+", r"\\\\", str(user))
			additionalParams = f'/usercontext "{user}" /normalwindow'
			if state.get("smart_cache_active", False):
				assert self.opsiclientd
				installed_product_ids = {
					poc.productId
					for poc in self.service_client.productOnClient_getObjects(  # ty: ignore[missing-attribute]
						clientId=config.get("global", "host_id"),
						productType="LocalbootProduct",
						installationStatus="installed",
						productId=[product.id for product in login_products],
						attributes=["productId"],
					)
				}
				with self.opsiclientd.getCacheService().use_cached_login_products(
					[product for product in login_products if product.id in installed_product_ids]
				):
					self.runActions(productInfo, additionalParams)
			else:
				self.runActions(productInfo, additionalParams)

		except Exception as err:
			logger.exception("Failed to process login actions: %s", err)
			self.setStatusMessage(_("Failed to process login actions: %s") % to_string(err))
			if state.get("smart_cache_active", False):
				self._should_cancel = True
				raise

	def processProductActionRequests(self) -> None:
		self.setStatusMessage(_("Getting action requests from config service"))

		try:
			assert self.opsiclientd

			if not self.service_client.connected:
				raise RuntimeError("Not connected to config service")

			productIds: list[str] = []
			productInfo: list[ProductInfo] = []
			includeProductIds: list[str] = []
			excludeProductIds: list[str] = []
			actionRequests = ["setup", "uninstall", "update", "always", "once", "custom"]

			if self.event.eventConfig.actionProcessorProductIds:
				current_pocs = self.service_client.productOnClient_getObjects(  # ty: ignore[missing-attribute]
					productType="LocalbootProduct",
					clientId=config.get("global", "host_id"),
					attributes=["actionRequest"],
					productId=self.event.eventConfig.actionProcessorProductIds,
				)
				pocs = []
				for product in self.event.eventConfig.actionProcessorProductIds:
					matches = [current_poc for current_poc in current_pocs if current_poc.productId == product]

					if not matches:
						logger.info("No ProductOnClient for product '%s' found. Creating.", product)
						pocs.append(ProductOnClient(product, "LocalbootProduct", config.get("global", "host_id"), actionRequest="setup"))
					elif len(matches) == 1:
						logger.debug("ProductOnClient for product '%s' found.", product)
						if matches[0].actionRequest is None:
							logger.info("Setting ProductOnClient for product '%s' to 'setup'", product)
							matches[0].actionRequest = "setup"
							pocs.append(matches[0])
					else:
						logger.error("Multiple ProductOnClient for product '%s' found. This should not be possible.", product)
				if pocs:
					self.service_client.productOnClient_updateObjects(pocs)  # ty: ignore[missing-attribute]
				# Now we have all ProductOnClient objects for the actionProcessorProductIds
				includeProductIds = self.event.eventConfig.actionProcessorProductIds
				actionRequests = []
			else:
				if self.event.eventInfo.get("product_ids"):
					includeProductIds = to_string_list(self.event.eventInfo["product_ids"])
					logger.notice("Got product IDs from eventConfig: %r", includeProductIds)
				else:
					includeProductIds, excludeProductIds = get_include_exclude_product_ids(
						self.service_client,
						self.event.eventConfig.includeProductGroupIds,
						self.event.eventConfig.excludeProductGroupIds,
					)

			for productOnClient in [
				poc
				for poc in self.service_client.productOnClient_getObjects(  # ty: ignore[missing-attribute]
					productType="LocalbootProduct",
					clientId=config.get("global", "host_id"),
					actionRequest=actionRequests,
					attributes=["productId", "actionRequest"],
					productId=includeProductIds,
				)
				if poc.productId not in excludeProductIds
			]:
				if productOnClient.productId not in productIds:
					# always process all actions - even if only some are in pending_product_ids!
					# if "installation_pending" in self.event.eventConfig.preconditions and productOnClient.productId not in state.get(
					# "pending_product_ids", []
					# ):
					# logger.info("Skipping product '%s' because it is not in pending_product_ids", productOnClient.productId)
					# continue
					productIds.append(productOnClient.productId)
					logger.notice(
						"   [%2s] product %-20s %s", len(productIds), productOnClient.productId + ":", productOnClient.actionRequest
					)

			try:
				cache_service = self.opsiclientd.getCacheService()
			except Exception as err:
				logger.debug("Cache service not available: %s", err)
				cache_service = None

			if not productIds:
				logger.notice("No product action requests set")
				self.setStatusMessage(_("No product action requests set"))
				state.set("pending_product_ids", [])
				state.delete("installation_pending")  # to get rid of previous flag, TODO: remove in future

				if self.event.eventConfig.useCachedConfig:
					if cache_service:
						cache_service.setConfigCacheObsolete()
					else:
						logger.warning("Cache service not available, cannot set config cache obsolete")

				if cache_service:
					cache_service.trim_product_cache(needed_products=[config.action_processor_name])

				try:
					self.cleanup_temp_dir()
				except Exception as err:
					logger.error(err)
			else:
				assert productIds

				if self.event.eventConfig.useCachedProducts:
					if not cache_service:
						raise RuntimeError(
							f"Event '{self.event.eventConfig.getId()}' uses cached products but cache service is not available"
						)

					if not self.event.eventConfig.cacheProducts and not cache_service.productCacheCompleted(
						self.service_client, productIds
					):
						raise EventProcessingCanceled(
							f"Event '{self.event.eventConfig.getId()}' uses cached products, does not cache products and product caching is not done"
						)

				depot_id = config.get("depot_server", "depot_id")
				for productOnDepot in self.service_client.productOnDepot_getObjects(  # ty: ignore[missing-attribute]
					productType="LocalbootProduct",
					depotId=depot_id,
					attributes=["productId", "productVersion", "packageVersion"],
					productId=productIds,
				):
					productInfo.append(
						ProductInfo(
							productOnDepot.productId,
							productOnDepot.productVersion,
							productOnDepot.packageVersion,
							"",
						)
					)

				for product in self.service_client.product_getObjects(  # ty: ignore[missing-attribute]
					attributes=["id", "name", "productVersion", "packageVersion"], id=productIds
				):
					for p_info in productInfo:
						if (
							p_info.id == product.id
							and p_info.productVersion == product.productVersion
							and p_info.packageVersion == product.packageVersion
						):
							p_info.name = product.name
							break

				self.processActionWarningTime(productInfo)

				logger.notice("Start processing action requests")
				if self.event.eventConfig.useCachedProducts and self.event.eventConfig.cacheProducts:
					logger.info("Event '%s' should cache products and uses cached products", self.event.eventConfig.getId())
					self.cache_products(
						wait_for_ending=True,
						wait_for_transfer_slot=self.event.eventConfig.waitForTransferSlot,
						fire_sync_completed_event=False,
					)

				if self.event.eventConfig.useCachedProducts:
					assert cache_service
					if cache_service.productCacheCompleted(self.service_client, productIds):
						logger.notice("Event '%s' uses cached products and product caching is done", self.event.eventConfig.getId())
					else:
						raise RuntimeError(f"Event '{self.event.eventConfig.getId()}' uses cached products but product caching is not done")

				logger.info("Setting pending product_ids before running actions: %s", productIds)
				state.set("pending_product_ids", productIds)
				# To get rid of previous flag, TODO: remove in future
				state.delete("installation_pending")

				if cache_service and not self.event.eventConfig.useCachedConfig:
					# Event like on_demand that does not use cached config - changes are not reflected in cache
					logger.info("Performing event that did not use cached config, setting config cache obsolete to suggest update")
					cache_service.setConfigCacheObsolete()

				param_prefix = "/" if RUNNING_ON_WINDOWS else "-"
				add_params = []
				if (includeProductIds or excludeProductIds) and "productlist" not in self.event.eventConfig.actionProcessorCommand:
					add_params.append(f"{param_prefix}processproducts {','.join(productIds)}")
				if RUNNING_ON_WINDOWS and not self.event.eventConfig.blockLogin:
					add_params.append(f"{param_prefix}normalwindow")
				additionalParams = " ".join(add_params)

				self.runActions(productInfo, additionalParams=additionalParams)

				try:
					if (
						cache_service
						and self.event.eventConfig.useCachedConfig
						and not self.service_client.productOnClient_getIdents(  # ty: ignore[missing-attribute]
							productType="LocalbootProduct",
							clientId=config.get("global", "host_id"),
							actionRequest=["setup", "uninstall", "update", "always", "once", "custom"],
						)
					):  # TODO: what about always scripts?
						# After having performed all cached actions, request new sync
						logger.info("No more actions to perform, setting config cache obsolete")
						cache_service.setConfigCacheObsolete()

					new_product_ids = []
					for poc in self.service_client.productOnClient_getIdents(  # ty: ignore[missing-attribute]
						returnType="dict",
						productType="LocalbootProduct",
						clientId=config.get("global", "host_id"),
						actionRequest=["setup", "uninstall", "update", "once", "custom"],
					):
						new_product_ids.append(poc["productId"])

					if cache_service:
						cache_service.reset_fulfilled_cache_requests(productIds)
						cache_service.trim_product_cache(needed_products=new_product_ids + [config.action_processor_name])

					logger.info("New product IDs with action request after runActions: %r", new_product_ids)

					# Update pending_product_ids to only include products from the original list.
					# This ensures that after a reboot, the "installation_pending" flag is set only
					# when there are still uncompleted product actions from the previous run.
					pending_product_ids = [pid for pid in new_product_ids if pid in productIds]
					logger.info("Setting pending product_ids after running actions: %s", pending_product_ids)
					state.set("pending_product_ids", pending_product_ids)
				except Exception as err:
					logger.error(err)
		except EventProcessingCanceled:
			raise
		except Exception as err:
			logger.exception("Failed to process product action requests: %s", err)
			self.setStatusMessage(_("Failed to process product action requests: %s") % str(err))
			timeline.addEvent(
				title="Failed to process product action requests",
				description=f"Failed to process product action requests ({self.name}): {err}",
				category="error",
				isError=True,
			)
		time.sleep(3)

	def runActions(self, productInfo: list[ProductInfo], additionalParams: str = "") -> None:
		productIds = [p.id for p in productInfo]
		description = f"Running actions {', '.join(productIds)}"
		if productInfo:
			prod_desc = [f"{p.id} {p.productVersion}-{p.packageVersion}" for p in productInfo]
			description = f"Running actions {', '.join(prod_desc)}"
		runActionsEventId = timeline.addEvent(title="Running actions", description=description, category="run_actions", durationEvent=True)

		try:
			assert self.opsiclientd
			smart_cache_login = self.isLoginEvent and state.get("smart_cache_active", False)
			if smart_cache_login:
				config.selectDepotserver(
					configService=self.service_client, mode="mount", event=self.event, productIds=productIds, use_product_cache=True
				)
			else:
				config.selectDepotserver(configService=self.service_client, mode="mount", event=self.event, productIds=productIds)
			if not additionalParams:
				additionalParams = ""
			if not self.event.getActionProcessorCommand():
				raise RuntimeError("No action processor command defined")

			if (
				sys.platform == "win32"
				and self.event.eventConfig.name == "gui_startup"
				and self.event.eventConfig.trustedInstallerDetection
			):
				# Wait for windows installer before Running Action Processor
				try:
					logger.notice("Getting windows installer status")
					self.setStatusMessage(_("Waiting for Windows updates to finish"))
					if self.opsiclientd.isWindowsInstallerBusy():
						logger.notice("Windows installer is running, waiting until upgrade process is finished")
						waitEventId = timeline.addEvent(
							title="Waiting for Windows updates to finish",
							description="Windows installer is running, waiting until upgrade process is finished",
							category="wait",
							durationEvent=True,
						)

						while self.opsiclientd.isWindowsInstallerBusy():
							time.sleep(10)
							logger.debug("Windows installer is running, waiting until upgrade process is finished")

						# We will use this information as soon as we know whether it is reliable
						try:
							is_windows_reboot_pending = self.opsiclientd.isWindowsRebootPending()
							logger.info("Windows reboot pending: %s", is_windows_reboot_pending)
						except Exception as err:
							logger.exception("Failed to get windows reboot pending status: %s", err)

						wait_time = float(config.get("global", "post_trusted_installer_delay"))
						logger.info("Windows installer finished, waiting %r s for potential reboot", wait_time)
						time.sleep(wait_time)
						logger.notice("Windows installer finished")
						timeline.setEventEnd(eventId=waitEventId)
					else:
						logger.notice("Windows installer not running")
				except Exception as err:
					logger.exception("Failed to get windows installer status: %s", err)

			self.setStatusMessage(_("Starting actions"))

			if RUNNING_ON_WINDOWS:
				# opsi-script is reading this value to get the depot url if not supplied via command line parameter
				set_registry_value("SOFTWARE\\opsi.org\\shareinfo", "depoturl", config.get("depot_server", "url"), registry_view=32)
				set_registry_value("SOFTWARE\\opsi.org\\shareinfo", "depotdrive", config.getDepotDrive(), registry_view=32)

			depotServerUsername = ""
			depotServerPassword = ""
			if not smart_cache_login:
				try:
					(depotServerUsername, depotServerPassword) = config.getDepotserverCredentials(configService=self.service_client)
				except Exception:
					if not self.event.eventConfig.useCachedProducts:
						raise
					logger.exception("Failed to get depotserver credentials, continuing because event uses cached products")
					depotServerUsername = "pcpatch"

			if not RUNNING_ON_WINDOWS and not smart_cache_login:
				self.mountDepotShare()

			# Update action processor
			if self.event.eventConfig.updateActionProcessor:
				if RUNNING_ON_WINDOWS and not smart_cache_login:
					self.mountDepotShare()
				self.updateActionProcessor()
				if RUNNING_ON_WINDOWS:
					self.umountDepotShare()

			# Get session and desktop
			sessionId = self.getSessionId()
			# action processor desktop can be one of current / winlogon / default
			desktop = self.event.eventConfig.actionProcessorDesktop
			if self.isLoginEvent:
				desktop = "default"

			# Choose desktop for action processor
			if RUNNING_ON_WINDOWS:
				if not sessionId:
					raise RuntimeError("No active display session found")

				if not desktop or (to_string_lower(desktop) == "current"):
					desktop = to_string_lower(self.opsiclientd.getCurrentActiveDesktopName(sessionId))
					if desktop.lower().replace("-", "") == "screensaver":
						logger.debug("Current active desktop is %r, using default desktop", desktop)
						desktop = "default"

				if not desktop:
					# Default desktop is winlogon
					desktop = "winlogon"

			if self.event.eventConfig.preActionProcessorCommand:
				try:
					logger.notice(
						"Starting pre action processor command '%s' in session '%s' on desktop '%s'",
						self.event.eventConfig.preActionProcessorCommand,
						sessionId,
						desktop,
					)
					self.opsiclientd.runCommandInSession(
						command=self.event.eventConfig.preActionProcessorCommand,
						session_id=sessionId,
						session_desktop=desktop,
						wait=True,
					)
				except Exception as err:
					logger.exception("Failed to run pre action processor command: %s", err)

			# Run action processor
			serviceSession = "none"
			try:
				cookie = self.service_client.session_cookie
				if cookie:
					serviceSession = cookie.split("=")[-1] or "none"
			except Exception:
				pass

			depot_path = config.get_depot_path()
			if RUNNING_ON_WINDOWS:
				depot_path = depot_path.replace("/", r"\\")

			actionProcessorCommand = config.replace(self.event.getActionProcessorCommand())
			actionProcessorCommand = actionProcessorCommand.replace("%service_url%", self.service_client.base_url or "?")
			actionProcessorCommand = actionProcessorCommand.replace("%service_session%", serviceSession)
			actionProcessorCommand = actionProcessorCommand.replace("%depot_path%", depot_path)
			actionProcessorCommand = actionProcessorCommand.replace(
				"%action_processor_productids%", ",".join(self.event.eventConfig.actionProcessorProductIds)
			)

			actionProcessorCommand += f" {additionalParams}"
			actionProcessorCommand = actionProcessorCommand.replace('"', '\\"')

			if RUNNING_ON_WINDOWS:
				command = (
					f'"{os.path.join(os.path.dirname(sys.argv[0]), "action_processor_starter.exe")}"'
					r' "%global.host_id%" "%global.opsi_host_key%" "%control_server.port%"'
					r' "%global.log_file%" "%global.log_level%" "%depot_server.url%"'
					f' "{config.getDepotDrive()}" "{depotServerUsername}" "{depotServerPassword}"'
					f' "{sessionId}" "{desktop}" '
					f' "{actionProcessorCommand}" "{self.event.eventConfig.actionProcessorTimeout}"'
				)
			else:
				command = actionProcessorCommand

			command = config.replace(command)

			if RUNNING_ON_WINDOWS:
				logger.notice("Starting action processor in session '%s' on desktop '%s'", sessionId, desktop)
				self.opsiclientd.runCommandInSession(
					command=command, session_id=sessionId, session_desktop=desktop, wait=True, hide_window=True, detach=True
				)
			else:
				(username, password) = (None, None)
				new_cmd = []
				cmd = command.split()
				skip_next = False
				for num, part in enumerate(cmd):
					if skip_next:
						skip_next = False
						continue
					if part.strip().lower() == "-username" and len(cmd) > num:
						username = cmd[num + 1].strip()
						skip_next = True
					elif part.strip().lower() == "-password" and len(cmd) > num:
						password = cmd[num + 1].strip()
						skip_next = True
					else:
						new_cmd.append(part)

				if cmd and cmd[0] and os.path.isfile(cmd[0]) and not os.access(cmd[0], os.X_OK):
					os.chmod(cmd[0], 0o0755)

				with tempfile.TemporaryDirectory() as tmpdir:
					logger.debug("Working in temp dir '%s'", tmpdir)
					if username is not None and password is not None:
						credentialfile = os.path.join(tmpdir, "credentials")
						with open(credentialfile, mode="w", encoding="utf-8") as cfile:
							cfile.write(f"username={username}\npassword={password}\n")
						new_cmd.extend(["-credentialfile", credentialfile])
						command = " ".join(new_cmd)

					self.setStatusMessage(_("Action processor is running"))

					with chdir(Path(tmpdir)):
						self.opsiclientd.runCommandInSession(
							command=command,
							session_id=self.getSessionId(allow_greeter_session=False),
							wait=True,
							timeout=self.event.eventConfig.actionProcessorTimeout,
						)

			if self.event.eventConfig.postActionProcessorCommand:
				sessionId = self.getSessionId()
				try:
					logger.notice(
						"Starting post action processor command '%s' in session '%s' on desktop '%s'",
						self.event.eventConfig.postActionProcessorCommand,
						sessionId,
						desktop,
					)
					self.opsiclientd.runCommandInSession(
						command=self.event.eventConfig.postActionProcessorCommand,
						session_id=sessionId,
						session_desktop=desktop,
						wait=True,
					)
				except Exception as err:
					logger.error("Failed to start post action processor command: %s", err)

			self.setStatusMessage(_("Actions completed"))
		finally:
			timeline.setEventEnd(eventId=runActionsEventId)
			self.umountDepotShare()

	def setEnvironment(self) -> None:
		try:
			logger.debug("Current environment:")
			for key, value in os.environ.items():
				logger.debug("   %s=%s", key, value)
			logger.debug("Updating environment")
			hostname = os.environ["COMPUTERNAME"]
			(homeDrive, homeDir) = os.environ["USERPROFILE"].split("\\")[0:2]
			# TODO: is this correct?
			username = config.get("global", "username")
			# TODO: Anwendungsdaten
			os.environ["APPDATA"] = f"{homeDrive}\\{homeDir}\\{username}\\AppData\\Roaming"
			os.environ["HOMEDRIVE"] = homeDrive
			os.environ["HOMEPATH"] = f"\\{homeDir}\\{username}"
			os.environ["LOGONSERVER"] = f"\\\\{hostname}"
			os.environ["SESSIONNAME"] = "Console"
			os.environ["USERDOMAIN"] = hostname
			os.environ["USERNAME"] = username
			os.environ["USERPROFILE"] = f"{homeDrive}\\{homeDir}\\{username}"
			logger.debug("Updated environment:")
			for key, value in os.environ.items():
				logger.debug("   %s=%s", key, value)
		except Exception as err:
			logger.error("Failed to set environment: %s", err)

	def abortActionCallback(self, choiceSubject: ChoiceSubject) -> None:
		logger.notice("Event aborted by user")
		self.actionCancelled = True

	def startActionCallback(self, choiceSubject: ChoiceSubject) -> None:
		logger.notice("Event wait canceled by user")
		self.waitCancelled = True

	def processActionWarningTime(self, productInfo: list[ProductInfo]) -> None:
		if not self.event.eventConfig.actionWarningTime:
			return
		assert self._notificationServer

		product_ids = [p.id for p in productInfo]
		template = config.get("opsiclientd_notifier", "product_info")
		product_list = ", ".join(
			template.replace("{id}", p.id or "")
			.replace("{name}", p.name or "")
			.replace("{productVersion}", p.productVersion or "")
			.replace("{packageVersion}", p.packageVersion or "")
			for p in productInfo
			if p.id != "opsi-script"
		)
		logger.info("Notifying user of actions to process %s (%s)", self.event, product_ids)
		cancelCounter = state.get(f"action_processing_cancel_counter_{self.event.eventConfig.name}", 0)
		# State action_processing_cancel_counter without appended event name is needed for notification server
		state.set("action_processing_cancel_counter", cancelCounter)

		waitEventId = timeline.addEvent(
			title="Action warning",
			description=(
				f"Notifying user of actions to process {self.event.eventConfig.getId()} ({', '.join(product_ids)})\n"
				f"actionWarningTime: {self.event.eventConfig.actionWarningTime}, "
				f"actionUserCancelable: {self.event.eventConfig.actionUserCancelable}, "
				f"cancelCounter: {cancelCounter}"
			),
			category="wait",
			durationEvent=True,
		)
		loc_products = _("Products")
		self._messageSubject.setMessage(f"{self.event.eventConfig.getActionMessage()}\n{loc_products}: {product_list}")
		choiceSubject = ChoiceSubject(id="choice")
		if cancelCounter < self.event.eventConfig.actionUserCancelable:
			choiceSubject.setChoices([_("Abort"), _("Start now")])
			choiceSubject.setCallbacks([self.abortActionCallback, self.startActionCallback])
		else:
			choiceSubject.setChoices([_("Start now")])
			choiceSubject.setCallbacks([self.startActionCallback])
		self._notificationServer.addSubject(choiceSubject)
		notifier_processes: list[Process] = []
		try:
			if self.event.eventConfig.actionNotifierActive and self.event.eventConfig.actionNotifierCommand:
				desktops = [self.event.eventConfig.actionNotifierDesktop]
				if RUNNING_ON_WINDOWS and self.event.eventConfig.actionNotifierDesktop == "all":
					desktops = ["winlogon", "default"]
				for desktop in desktops:
					notifier_process = self.startNotifierApplication(
						command=self.event.eventConfig.actionNotifierCommand, notifierId="action", desktop=desktop
					)
					if notifier_process:
						notifier_processes.append(notifier_process)

			timeout = int(self.event.eventConfig.actionWarningTime)
			endTime = time.time() + timeout
			while timeout > 0 and not self.actionCancelled and not self.waitCancelled:
				now = time.time()
				minutes = 0
				seconds = endTime - now
				if seconds >= 60:
					minutes = int(seconds / 60)
					seconds -= minutes * 60
				seconds = int(seconds)
				seconds = max(seconds, 0)
				minutes = max(minutes, 0)
				self.setStatusMessage(
					_("Event %s: action processing will start in %s:%s")
					% (self.event.eventConfig.getName(), f"{minutes:02d}", f"{seconds:02d}")
				)
				if endTime - now <= 0:
					break
				self._cancelable_sleep(1)

			if self.waitCancelled:
				timeline.addEvent(
					title="Action processing started by user",
					description="Action processing wait time canceled by user",
					category="user_interaction",
				)

			if self.actionCancelled:
				cancelCounter += 1
				state.set(f"action_processing_cancel_counter_{self.event.eventConfig.name}", cancelCounter)
				logger.notice(
					"Action processing canceled by user for the %d. time (max: %d)",
					cancelCounter,
					self.event.eventConfig.actionUserCancelable,
				)
				timeline.addEvent(
					title="Action processing canceled by user",
					description=(
						f"Action processing canceled by user for the {cancelCounter}. time"
						f" (max: {self.event.eventConfig.actionUserCancelable})"
					),
					category="user_interaction",
				)
				raise CanceledByUserError("Action processing canceled by user")
			state.set(f"action_processing_cancel_counter_{self.event.eventConfig.name}", 0)
		finally:
			timeline.setEventEnd(waitEventId)
			try:
				if self._notificationServer:
					self._notificationServer.requestEndConnections()
					self._notificationServer.removeSubject(choiceSubject)
				if notifier_processes:
					# Wait a bit for notifiers to end
					for _sec in range(3):
						if not any(p.is_running() for p in notifier_processes):
							break
						time.sleep(1)
					for notifier_process in notifier_processes:
						if notifier_process.is_running():
							logger.info("Stopping notifier with pid %s", notifier_process.pid)
							notifier_process.stop()
			except Exception as err:
				logger.exception(err)

	def abortShutdownCallback(self, choiceSubject: ChoiceSubject) -> None:
		logger.notice("Shutdown aborted by user")
		self._shutdownWarningRepetitionTime = self.event.eventConfig.shutdownWarningRepetitionTime
		self._shutdownWarningTime = self.event.eventConfig.shutdownWarningTime
		selected = choiceSubject.getChoices()[choiceSubject.getSelectedIndexes()[0]]
		match = re.search(r"(\d+):00", selected)
		if match:
			self._shutdownWarningTime = self.event.eventConfig.shutdownWarningTimeAfterTimeSelect
			hour = int(match.group(1))
			now = datetime.datetime.now().astimezone()
			shutdown_time = datetime.datetime.now().astimezone()
			if now.hour > hour:
				shutdown_time += datetime.timedelta(days=1)
			shutdown_time = shutdown_time.replace(hour=hour, minute=0, second=0)
			self._shutdownWarningRepetitionTime = int((shutdown_time - now).total_seconds())
		logger.notice(
			"User selected '%s', shutdownWarningRepetitionTime=%s, shutdownWarningTime=%s",
			selected,
			self._shutdownWarningRepetitionTime,
			self._shutdownWarningTime,
		)
		self.shutdownCancelled = True

	def startShutdownCallback(self, choiceSubject: ChoiceSubject) -> None:
		logger.notice("Shutdown wait canceled by user")
		self.shutdownWaitCancelled = True

	def isRebootRequested(self) -> bool:
		if self.event.eventConfig.reboot:
			return True
		return bool(self.event.eventConfig.processShutdownRequests and self.opsiclientd and self.opsiclientd.isRebootRequested())

	def isShutdownRequested(self) -> bool:
		if self.event.eventConfig.shutdown:
			return True
		return bool(self.event.eventConfig.processShutdownRequests and self.opsiclientd and self.opsiclientd.isShutdownRequested())

	def processShutdownRequests(self) -> None:
		try:
			assert self.opsiclientd
			shutdown = self.isShutdownRequested()
			reboot = self.isRebootRequested()
			if reboot or shutdown:
				if reboot:
					timeline.addEvent(title="Reboot requested", category="system")
					self.setStatusMessage(_("Reboot requested"))
				else:
					timeline.addEvent(title="Shutdown requested", category="system")
					self.setStatusMessage(_("Shutdown requested"))

				if self._shutdownWarningTime:
					if self.event.eventConfig.shutdownNotifierActive and not self.event.eventConfig.shutdownNotifierCommand:
						raise ConfigurationError(
							f"Event {self.event.eventConfig.getName()} defines shutdownWarningTime but shutdownNotifierCommand is not set"
						)
					assert self._notificationServer
					self._notificationServer.requestEndConnections()
					while True:
						shutdownCancelCounter = state.get("shutdown_cancel_counter", 0)
						waitEventId = None
						if reboot:
							logger.info("Notifying user of reboot")
							waitEventId = timeline.addEvent(
								title="Reboot warning",
								description=(
									"Notifying user of reboot\n"
									f"shutdownWarningTime: {self.event.eventConfig.shutdownWarningTime}, "
									f"shutdownWarningTimeAfterTimeSelect: {self.event.eventConfig.shutdownWarningTimeAfterTimeSelect}, "
									f"shutdownUserSelectableTime: {self.event.eventConfig.shutdownUserSelectableTime}, "
									f"shutdownLatestSelectableHour: {self.event.eventConfig.shutdownLatestSelectableHour}, "
									f"shutdownUserCancelable: {self.event.eventConfig.shutdownUserCancelable}, "
									f"shutdownCancelCounter: {shutdownCancelCounter}"
								),
								category="wait",
								durationEvent=True,
							)
						else:
							logger.info("Notifying user of shutdown")
							waitEventId = timeline.addEvent(
								title="Shutdown warning",
								description=(
									"Notifying user of shutdown\n"
									f"shutdownWarningTime: {self.event.eventConfig.shutdownWarningTime}, "
									f"shutdownWarningTimeAfterTimeSelect: {self.event.eventConfig.shutdownWarningTimeAfterTimeSelect}, "
									f"shutdownUserSelectableTime: {self.event.eventConfig.shutdownUserSelectableTime}, "
									f"shutdownLatestSelectableHour: {self.event.eventConfig.shutdownLatestSelectableHour}, "
									f"shutdownUserCancelable: {self.event.eventConfig.shutdownUserCancelable}, "
									f"shutdownCancelCounter: {shutdownCancelCounter}"
								),
								category="wait",
								durationEvent=True,
							)

						self.shutdownCancelled = False
						self.shutdownWaitCancelled = False

						shutdownWarningMessage = self.event.eventConfig.getShutdownWarningMessage()
						if isinstance(self.event, SyncCompletedEvent):
							try:
								products: dict[str, dict[str, str]] = self.opsiclientd.getCacheService().getProductCacheState()["products"]
								template = config.get("opsiclientd_notifier", "product_info")
								product_list = ", ".join(
									template.replace("{id}", p_id)
									.replace("{name}", p.get("name", ""))
									.replace("{productVersion}", p.get("productVersion", ""))
									.replace("{packageVersion}", p.get("packageVersion", ""))
									for p_id, p in products.items()
									if p_id != "opsi-script"
								)
								if product_list:
									loc_products = _("Products")
									shutdownWarningMessage += f"\n{loc_products}: {product_list}"
							except Exception as stateErr:
								logger.exception(stateErr)
						self._messageSubject.setMessage(shutdownWarningMessage)

						choiceSubject = ChoiceSubject(id="choice")

						def set_choices_and_callbacks(
							choice_subject: ChoiceSubject, shutdown_cancel_counter: int = shutdownCancelCounter
						) -> None:
							choices = []
							if reboot:
								choices.append(_("Reboot now"))
							else:
								choices.append(_("Shutdown now"))
							callbacks = [self.startShutdownCallback]

							logger.info(
								"Shutdown cancel counter: %s/%s", shutdown_cancel_counter, self.event.eventConfig.shutdownUserCancelable
							)
							if shutdown_cancel_counter < self.event.eventConfig.shutdownUserCancelable:
								if self.event.eventConfig.shutdownUserSelectableTime:
									hour = time.localtime().tm_hour
									while len(choices) < 24:
										hour += 1
										if hour == 24:
											hour = 0
										if reboot:
											choices.append(_("Reboot at %s") % f" {hour:02d}:00")
										else:
											choices.append(_("Shutdown at %s") % f" {hour:02d}:00")
										callbacks.append(self.abortShutdownCallback)
										if hour == self.event.eventConfig.shutdownLatestSelectableHour:
											break
								else:
									if reboot:
										choices.append(_("Reboot later"))
									else:
										choices.append(_("Shutdown later"))
									callbacks.append(self.abortShutdownCallback)

							choice_subject.setChoices(choices)
							choice_subject.setCallbacks(callbacks)

						set_choices_and_callbacks(choiceSubject)
						self._notificationServer.addSubject(choiceSubject)

						failed_to_start_notifier = False
						notifier_processes: list[Process] = []
						desktops = [self.event.eventConfig.shutdownNotifierDesktop]

						if RUNNING_ON_WINDOWS and self.event.eventConfig.shutdownNotifierDesktop == "all":
							desktops = ["winlogon", "default"]

						notifierId: Literal["shutdown", "shutdown_select"] = "shutdown"
						shutdownNotifierCommand = self.event.eventConfig.shutdownNotifierCommand or ""
						if self.event.eventConfig.shutdownUserSelectableTime and len(choiceSubject.getChoices()) > 1:
							notifierId = "shutdown_select"
							shutdownNotifierCommand = shutdownNotifierCommand.replace("shutdown.ini", "shutdown_select.ini")

						if self.event.eventConfig.shutdownNotifierActive:
							for desktop in desktops:
								notifier_process = self.startNotifierApplication(
									command=shutdownNotifierCommand, notifierId=notifierId, desktop=desktop
								)
								if notifier_process:
									notifier_processes.append(notifier_process)
								else:
									logger.error("Failed to start shutdown notifier, shutdown will not be executed")
									failed_to_start_notifier = True

						current_hour = time.localtime().tm_hour
						timeout = int(self._shutdownWarningTime)
						endTime = time.time() + timeout
						while (timeout > 0) and not self.shutdownCancelled and not self.shutdownWaitCancelled and not self._should_cancel:
							if current_hour != time.localtime().tm_hour:
								# Remove choices which are in the past
								set_choices_and_callbacks(choiceSubject)
								current_hour = time.localtime().tm_hour
							now = time.time()
							minutes = 0
							seconds = endTime - now
							if seconds >= 60:
								minutes = int(seconds / 60)
								seconds -= minutes * 60
							seconds = int(seconds)
							seconds = max(seconds, 0)
							minutes = max(minutes, 0)
							if reboot:
								self.setStatusMessage(_("Reboot in %s:%s") % (f"{minutes:02d}", f"{seconds:02d}"))
							else:
								self.setStatusMessage(_("Shutdown in %s:%s") % (f"{minutes:02d}", f"{seconds:02d}"))
							if endTime - now <= 0:
								break
							self._cancelable_sleep(1)

						try:
							if self._notificationServer:
								self._notificationServer.requestEndConnections()
								self._notificationServer.removeSubject(choiceSubject)
							if notifier_processes:
								# Wait a bit for notifiers to end
								for _sec in range(3):
									if not any(p.is_running() for p in notifier_processes):
										break
									time.sleep(1)
								for notifier_process in notifier_processes:
									if notifier_process.is_running():
										logger.info("Stopping notifier with pid %s", notifier_process.pid)
										notifier_process.stop()
						except Exception as err:
							logger.exception(err)

						self._messageSubject.setMessage("")

						timeline.setEventEnd(waitEventId)

						if self.shutdownWaitCancelled:
							if reboot:
								timeline.addEvent(
									title="Reboot started by user",
									description="Reboot wait time canceled by user",
									category="user_interaction",
								)
							else:
								timeline.addEvent(
									title="Shutdown started by user",
									description="Shutdown wait time canceled by user",
									category="user_interaction",
								)

						if self.should_cancel():
							raise EventProcessingCanceled()

						if self.shutdownCancelled or failed_to_start_notifier or self._should_cancel:
							self.opsiclientd.setBlockLogin(False)
							shutdown_type = "Reboot" if reboot else "Shutdown"

							if failed_to_start_notifier:
								message = f"{shutdown_type} canceled because user could not be notified."
								logger.warning(message)
								timeline.addEvent(title=f"{shutdown_type} canceled (notifier error)", description=message, category="error")
							else:
								shutdownCancelCounter += 1
								state.set("shutdown_cancel_counter", shutdownCancelCounter)
								message = (
									f"{shutdown_type} canceled by user for the {shutdownCancelCounter}. time"
									f" (max: {self.event.eventConfig.shutdownUserCancelable})."
								)
								if self._shutdownWarningRepetitionTime >= 0:
									rep_at = datetime.datetime.now().astimezone() + datetime.timedelta(
										seconds=self._shutdownWarningRepetitionTime
									)
									message += (
										f" Shutdown warning will be repeated in {self._shutdownWarningRepetitionTime:.0f}"
										f" seconds at {rep_at.strftime('%H:%M:%S')}"
									)
								logger.notice(message)

								timeline.addEvent(
									title=f"{shutdown_type} canceled by user", description=message, category="user_interaction"
								)

							if self._shutdownWarningRepetitionTime >= 0:
								rep_at = datetime.datetime.now().astimezone() + datetime.timedelta(
									seconds=self._shutdownWarningRepetitionTime
								)
								logger.info(
									"Shutdown warning will be repeated in %d seconds at %s",
									self._shutdownWarningRepetitionTime,
									rep_at.strftime("%H:%M:%S"),
								)
								exact_time_passed = self._cancelable_sleep(self._shutdownWarningRepetitionTime)
								if not exact_time_passed:
									# Time jump possibly caused by standby
									# Use shutdownWarningTime, not shutdownWarningTimeAfterTimeSelect
									logger.notice(
										"Time jump possibly caused by standby, using shutdownWarningTime, not shutdownWarningTimeAfterTimeSelect"
									)
									self._shutdownWarningTime = self.event.eventConfig.shutdownWarningTime
								continue
						break
				if reboot:
					timeline.addEvent(title="Rebooting", category="system")
					self.opsiclientd.rebootMachine()
				elif shutdown:
					timeline.addEvent(title="Shutting down", category="system")
					self.opsiclientd.shutdownMachine()
		except EventProcessingCanceled:
			raise
		except Exception as err:
			logger.exception(err)

	def inWorkingWindow(self) -> bool:
		start_str, end_str, now = (None, None, None)
		try:
			# Working window is specified like: 07:00-22:00
			start_str, end_str = self.event.eventConfig.workingWindow.split("-")
			start = datetime.time(int(start_str.split(":")[0]), int(start_str.split(":")[1]))
			end = datetime.time(int(end_str.split(":")[0]), int(end_str.split(":")[1]))
			now = datetime.datetime.now().astimezone().time()

			logger.debug("Working window configuration: start=%s, end=%s, now=%s", start, end, now)

			in_window = False
			if start <= end:
				in_window = start <= now <= end
			else:
				# Crosses midnight
				in_window = now >= start or now <= end

			if in_window:
				logger.info("Current time %s is within the configured working window (%s-%s)", now, start, end)
				return True

			logger.info("Current time %s is outside the configured working window (%s-%s)", now, start, end)
			return False

		except Exception as err:
			logger.exception("Working window processing failed (start=%s, end=%s, now=%s): %s", start_str, end_str, now, err)
			return True

	def cache_products(
		self, wait_for_ending: bool = False, wait_for_transfer_slot: bool = True, fire_sync_completed_event: bool = True
	) -> None:
		assert self.opsiclientd

		if self.opsiclientd.getCacheService().isCachingActionProducts():
			logger.info("Already caching products")
			return

		self.setStatusMessage(_("Caching products"))
		try:
			self._currentProgressSubjectProxy.attachObserver(self._detailSubjectProxy)
			if self.opsiclientd.getCacheService().cacheProducts(
				waitForEnding=wait_for_ending,
				waitForTransferSlot=wait_for_transfer_slot,
				productProgressObserver=self._currentProgressSubjectProxy,
				overallProgressObserver=self._overallProgressSubjectProxy,
				dynamicBandwidth=self.event.eventConfig.cacheDynamicBandwidth,
				maxBandwidth=self.event.eventConfig.cacheMaxBandwidth,
				fireSyncCompletedEvent=fire_sync_completed_event,
			):
				self.setStatusMessage(_("Products cached"))
		finally:
			self._detailSubjectProxy.setMessage("")
			try:
				self._currentProgressSubjectProxy.detachObserver(self._detailSubjectProxy)
				self._currentProgressSubjectProxy.reset()
				self._overallProgressSubjectProxy.reset()
			except Exception as err:
				logger.exception(err)

	def sync_config(self, wait_for_ending: bool = False) -> None:
		assert self.opsiclientd
		if self.opsiclientd.getCacheService().isConfigCacheServiceWorking():
			logger.info("Already syncing config")
			return

		if self.event.eventConfig.syncConfigToServer:
			self.setStatusMessage(_("Syncing config to server"))
			self.opsiclientd.getCacheService().syncConfigToServer(waitForEnding=True)
			self.setStatusMessage(_("Sync completed"))

		if self.event.eventConfig.syncConfigFromServer:
			self.setStatusMessage(_("Syncing config from server"))
			self.opsiclientd.getCacheService().syncConfigFromServer(waitForEnding=wait_for_ending)
			if wait_for_ending:
				self.setStatusMessage(_("Sync completed"))

	def cleanup_temp_dir(self) -> None:
		tmp_dir = config.get("global", "tmp_dir")
		if not RUNNING_ON_WINDOWS or not config.get("global", "tmp_dir_cleanup") or not tmp_dir:
			return
		logger.notice("Cleaning up temp dir %r", tmp_dir)

		for path in Path(tmp_dir).iterdir():
			if path.is_dir():
				shutil.rmtree(path)
			else:
				path.unlink()

	def wait_for_service_connection(self) -> None:
		try:
			if not self.service_client.connected:
				service_url = self.service_client.base_url
				cancellable_after = 0
				timeout = 30
				try:
					cancellable_after = to_int(config.get("config_service", "user_cancelable_after"))
					timeout = to_int(config.get("config_service", "connection_timeout"))
				except Exception as err:
					logger.error(err)

				if cancellable_after >= 0:
					logger.info("User is allowed to cancel connection after %d seconds", cancellable_after)

				self._serviceUrlSubject.setMessage(service_url)
				self.setStatusMessage(_("Connecting to config server '%s'") % service_url)

				start_time = time.time()
				is_cancelable = False
				is_canceled = False

				def cancel_callback(choiceSubject: ChoiceSubject) -> None:
					nonlocal is_canceled
					is_canceled = True

				while True:
					if self.service_client.connected:
						logger.info("Connected to config server")
						break

					if is_canceled:
						error = f"Failed to connect to config service '{service_url}': Canceled by user"
						logger.error(error)
						raise CanceledByUserError(error)

					wait_time = round(time.time() - start_time)
					time_remaining = timeout - wait_time

					if time_remaining <= 0:
						error = f"Failed to connect to config service '{service_url}': Timed out after {wait_time} seconds"
						logger.error(error)
						raise RuntimeError(error)

					logger.debug(
						"Waiting for service connection (service_url: %r / %r, timeout: %d, cancellable after: %d, wait_time: %d, time_remaining: %d, is_cancelable: %r)",
						self.service_client.base_url,
						service_url,
						timeout,
						cancellable_after,
						wait_time,
						time_remaining,
						is_cancelable,
					)
					if self._detailSubjectProxy:
						self._detailSubjectProxy.setMessage(_("Timeout: %ds") % time_remaining)
					if self.service_client.base_url != service_url:
						logger.info("Service URL changed from %r to %r", service_url, self.service_client.base_url)
						service_url = self.service_client.base_url
						self._serviceUrlSubject.setMessage(service_url)
						self.setStatusMessage(_("Connecting to config server '%s'") % service_url)

					if (not is_cancelable) and cancellable_after > 0 and wait_time >= cancellable_after and self._notificationServer:
						logger.info("User is now allowed to cancel connection after %d seconds", wait_time)
						is_cancelable = True
						self._choiceSubject = ChoiceSubject(id="choice")
						assert self._choiceSubject
						self._choiceSubject.setChoices(["Stop connection"])
						self._choiceSubject.setCallbacks([cancel_callback])
						self._notificationServer.addSubject(self._choiceSubject)

					time.sleep(1)
		finally:
			service_url = self.service_client.base_url
			self._serviceUrlSubject.setMessage(service_url)
			if self.service_client.connected:
				self.setStatusMessage(_("Connected to config server '%s'") % service_url)
			else:
				self.setStatusMessage(_("Failed to connect to config server '%s'") % service_url)

			self._detailSubjectProxy.setMessage("")

			if self._notificationServer and self._choiceSubject:
				self._notificationServer.removeSubject(self._choiceSubject)

	def run(self) -> None:
		with log_context({"instance": f"event processing {self.event.eventConfig.getId()}"}):
			assert self.opsiclientd
			timelineEventId = None
			notifier_processes: list[Process] = []

			try:
				if self.event.eventConfig.workingWindow and not self.inWorkingWindow():
					logger.notice("We are not in the configured working window, stopping Event")
					return
				logger.notice(
					"============= EventProcessingThread for occurrcence of event '%s' started =============",
					self.event.eventConfig.getId(),
				)
				timelineEventId = timeline.addEvent(
					title=f"Processing event {self.event.eventConfig.getName()}",
					description=f"EventProcessingThread for occurrcence of event '{self.event.eventConfig.getId()}' ({self.name}) started",
					category="event_processing",
					durationEvent=True,
				)
				self.running = True
				self.actionCancelled = False
				self.waitCancelled = False
				self._set_cancelable(True)
				self.opsiclientd.setBlockLogin(self.event.eventConfig.blockLogin)

				try:
					config.set_temporary_depot_path(None)
					config.setTemporaryDepotDrive(None)
					self.permanent_service_connection.set_temporary_service_url(None)

					self.startNotificationServer()
					try:
						self.setActionProcessorInfo()
					except Exception as err:
						logger.error("Failed to set action processor info: %s", err)
					self._messageSubject.setMessage(self.event.eventConfig.getActionMessage())

					self.setStatusMessage(_("Processing event %s") % self.event.eventConfig.getName())

					if self.event.eventConfig.logoffCurrentUser:
						logoff_session()
						time.sleep(15)
					elif self.event.eventConfig.lockWorkstation:
						lock_session()
						time.sleep(15)

					if self.should_cancel():
						raise EventProcessingCanceled()

					if self.event.eventConfig.eventNotifierActive and self.event.eventConfig.eventNotifierCommand:
						notifierId: Literal["userlogin", "event"] = "userlogin" if self.event.eventConfig.actionType == "login" else "event"
						desktops = [self.event.eventConfig.eventNotifierDesktop]
						if RUNNING_ON_WINDOWS and self.event.eventConfig.eventNotifierDesktop == "all":
							desktops = ["winlogon", "default"]
						for desktop in desktops:
							notifier_process = self.startNotifierApplication(
								command=self.event.eventConfig.eventNotifierCommand, notifierId=notifierId, desktop=desktop
							)
							if notifier_process:
								notifier_processes.append(notifier_process)

					if self.event.eventConfig.useCachedConfig:
						if self.opsiclientd.getCacheService().configCacheCompleted():
							logger.notice("Event '%s' uses cached config and config caching is done", self.event.eventConfig.getId())
							self.permanent_service_connection.set_temporary_service_url(CACHE_SERVICE_URL)
						else:
							raise RuntimeError(
								f"Event '{self.event.eventConfig.getId()}' uses cached config but config caching is not done"
							)

					self.permanent_service_connection.assert_connected()
					if self.event.eventConfig.getConfigFromService or self.event.eventConfig.processActions:
						logger.notice("Waiting for connection to config server")
						self.wait_for_service_connection()

						if self.event.eventConfig.getConfigFromService:
							config.readConfigFile()
							self.getConfigFromService()
							if self.event.eventConfig.updateConfigFile:
								config.updateConfigFile()

						if self.event.eventConfig.processActions:
							if self.should_cancel():
								raise EventProcessingCanceled()
							self._set_cancelable(False)

							if self.event.eventConfig.actionType == "login":
								self.processUserLoginActions()
							else:
								self.processProductActionRequests()

					if self.should_cancel():
						raise EventProcessingCanceled()
					self._set_cancelable(False)

					shutdown_or_reboot = self.isShutdownRequested() or self.isRebootRequested()
					if self.event.eventConfig.syncConfigToServer or self.event.eventConfig.syncConfigFromServer:
						self.sync_config(wait_for_ending=shutdown_or_reboot)

					if (
						self.event.eventConfig.cacheProducts
						and not self.event.eventConfig.useCachedProducts
						and not (self.isLoginEvent and state.get("smart_cache_active", False))
					):
						self.cache_products(wait_for_ending=shutdown_or_reboot)

				finally:
					self._messageSubject.setMessage("")
					if self.event.eventConfig.writeLogToService:
						try:
							self.writeLogToService()
						except Exception as err:
							logger.exception(err)

					self.permanent_service_connection.set_temporary_service_url(None)

					# if cancelled, skip further execution
					if not self.should_cancel():
						if self.event.eventConfig.postEventCommand:
							logger.notice("Running post event command '%s'", self.event.eventConfig.postEventCommand)
							try:
								proc = run_script(self.event.eventConfig.postEventCommand, timeout=300)
								logger.info(
									"Post event command '%s' output: %s", self.event.eventConfig.postEventCommand, proc.get_output_text()
								)
							except ProcessError as err:
								logger.error(err)

						# processActions is False for passive events like sync/sync_completed
						if self.event.eventConfig.processActions:
							self._set_cancelable(False)
						else:
							self._set_cancelable(True)
						self.processShutdownRequests()
						# Shutdown / reboot not cancelable if triggered by opsi script
						self._set_cancelable(False)

						if self.opsiclientd.isShutdownTriggered():
							self.setStatusMessage(_("Shutting down machine"))
						elif self.opsiclientd.isRebootTriggered():
							self.setStatusMessage(_("Rebooting machine"))
						else:
							self.setStatusMessage(_("Unblocking login"))

						if self.opsiclientd.isRebootTriggered() or self.opsiclientd.isShutdownTriggered():
							if os.path.exists(config.restart_marker):
								os.remove(config.restart_marker)
						else:
							self.opsiclientd.setBlockLogin(False)

			except EventProcessingCanceled as err:
				logger.notice("Processing of event %s canceled", self.event)
				description = f"Processing of event {self.event} ({self.name}) canceled"
				if str(err):
					description += f": {err}"
				timeline.addEvent(
					title=f"Processing of event {self.event.eventConfig.getName()} canceled",
					description=description,
					category="event_processing",
					isError=True,
				)
			except Exception as err:
				logger.exception("Failed to process event %s: %s", self.event, err)
				timeline.addEvent(
					title=f"Failed to process event {self.event.eventConfig.getName()}",
					description=f"Failed to process event {self.event} ({self.name}): {err}",
					category="event_processing",
					isError=True,
				)

			self.setStatusMessage("")
			self.stopNotificationServer()
			if notifier_processes:
				# Wait a bit for notifiers to end
				for _sec in range(3):
					if not any(p.is_running() for p in notifier_processes):
						break
					time.sleep(1)
				for notifier_process in notifier_processes:
					if notifier_process.is_running():
						logger.info("Stopping notifier with pid %s", notifier_process.pid)
						notifier_process.stop()

			self.opsiclientd.setBlockLogin(False)
			self.running = False
			logger.notice("============= EventProcessingThread for event '%s' ended =============", self.event.eventConfig.getId())
			if timelineEventId:
				timeline.setEventEnd(eventId=timelineEventId)

			if os.path.exists(config.restart_marker):
				logger.notice("Restart marker found, restarting in 3 seconds")
				self.opsiclientd.restart(3)
