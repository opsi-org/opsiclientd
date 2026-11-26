# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Application state.
"""

from __future__ import annotations

import json
import os
import threading
from pathlib import Path
from typing import Any, Self, cast

from opsi.logging import get_logger
from opsi.opsi.service.model.type import to_bool, to_string
from opsi.system.session import get_display_sessions

from opsiclientd.Config import OPSI_SETUP_USER_NAME, Config
from opsiclientd.SystemCheck import RUNNING_ON_DARWIN, RUNNING_ON_LINUX, RUNNING_ON_WINDOWS

config = Config()
logger = get_logger()


class State:
	_instance: State | None = None

	def __new__(cls, *args: Any, **kwargs: Any) -> Self:
		if cls._instance is None:
			cls._instance = super().__new__(cls, *args, **kwargs)
		return cast(Self, cls._instance)

	def __init__(self) -> None:
		if getattr(self, "_initialized", False):
			return
		self._initialized = True
		self._state: dict[str, Any] = {}
		self._stateFile: str | None = None
		self._stateLock = threading.Lock()

	def start(self) -> None:
		self._stateFile = config.get("global", "state_file")
		self._readStateFile()
		self.set("shutdown_cancel_counter", 0)

	def initialize(self) -> None:
		# Setup may load state before the daemon starts; unlike start(), do not reset counters.
		if self._stateFile is None:
			self._stateFile = config.get("global", "state_file")
			self._readStateFile()

	def _readStateFile(self) -> None:
		with self._stateLock:
			try:
				assert self._stateFile
				if os.path.exists(self._stateFile):
					with open(self._stateFile, "r", encoding="utf8") as stateFile:
						jsonstr = stateFile.read()

					self._state = json.loads(jsonstr)
			except Exception as error:
				logger.error("Failed to read state file '%s': %s", self._stateFile, error)

	def _writeStateFile(self) -> None:
		with self._stateLock:
			try:
				assert self._stateFile
				jsonstr = json.dumps(self._state)
				if not os.path.exists(os.path.dirname(self._stateFile)):
					os.makedirs(os.path.dirname(self._stateFile))

				with open(self._stateFile, "w", encoding="utf8") as stateFile:
					stateFile.write(jsonstr)
			except Exception as error:
				logger.error("Failed to write state file '%s': %s", self._stateFile, error)

	def get(self, name: str, default: Any = None) -> Any:
		name = to_string(name)
		if name == "user_logged_in":
			if RUNNING_ON_WINDOWS:
				for session in get_display_sessions():
					if session.user and session.user != OPSI_SETUP_USER_NAME:
						return True
			elif RUNNING_ON_LINUX:
				return bool(get_display_sessions(one_session_per_user=False, only_usable=False, only_user_sessions=True))
			elif RUNNING_ON_DARWIN and Path("/dev/console").owner() != "root":
				return True
			return False
		if name == "products_cached":
			return self._state.get("product_cache_service", {}).get("products_cached", default)
		if name == "config_cached":
			return self._state.get("config_cache_service", {}).get("config_cached", default)
		if name == "smart_cache_active":
			return to_bool(self._state.get(name, False))
		if "cancel_counter" in name:
			return self._state.get(name, 0)
		if name == "installation_pending":
			return to_bool(self._state.get("installation_pending", False)) or len(self._state.get("pending_product_ids", [])) > 0
		if name == "message_of_the_day":
			return self._state.get("message_of_the_day", default)
		try:
			return self._state[name]
		except KeyError:
			logger.warning("Unknown state name '%s', returning default '%s'", name, default)
			return default

	def delete(self, name: str) -> None:
		name = to_string(name)
		logger.debug("Deleting state '%s'", name)
		if name in self._state:
			del self._state[name]
			self._writeStateFile()

	def set(self, name: str, value: Any) -> None:
		name = to_string(name)
		logger.debug("Setting state '%s' to %s", name, value)
		self._state[name] = value
		self._writeStateFile()
