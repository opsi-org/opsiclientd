# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
test_config
"""

import json
import logging
import shutil
import sys
from copy import deepcopy
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from opsi.logging import DEBUG, INFO, LOG_DEBUG, logger

from opsiclientd import parser
from opsiclientd.Config import (
	Config,
	NoConfigOptionFoundException,
	SectionNotFoundException,
)
from opsiclientd.Opsiclientd import Opsiclientd
from opsiclientd.State import State

from .utils import default_config  # noqa

config = Config()


def test_getting_unknown_section_fails() -> None:
	with pytest.raises(SectionNotFoundException):
		config.get("nothing", "bla")


def test_default_paths_exist_per_os() -> None:
	assert config.WINDOWS_DEFAULT_PATHS
	assert config.LINUX_DEFAULT_PATHS
	assert config.MACOS_DEFAULT_PATHS


@pytest.mark.windows
def test_config_system_defaults_windows() -> None:
	for option in ("log_dir", "state_file", "timeline_db", "server_cert_dir"):
		assert config.get("global", option).lower().startswith("c:")
	assert config.get("cache_service", "storage_dir").lower().startswith("c:")
	assert config.get("system", "program_files_dir")


@pytest.mark.linux
@pytest.mark.darwin
def test_config_system_defaults_posix() -> None:
	for option in ("log_dir", "state_file", "timeline_db", "server_cert_dir"):
		assert config.get("global", option).startswith("/")
	assert config.get("cache_service", "storage_dir").startswith("/")


def test_getting_unknown_option_fails() -> None:
	with pytest.raises(NoConfigOptionFoundException):
		config.get("global", "non_existing_option")


def test_smart_cache_active_state_persists_in_state_file(tmp_path: Path) -> None:
	config_file = tmp_path / "opsiclientd.conf"
	config_file.write_text("[global]\n[cache_service]\nsmart_cache_active = false\n", encoding="utf-8")
	state_file = tmp_path / "state.json"
	state_file.write_text('{"existing": "preserved"}', encoding="utf-8")
	state = State()
	service = MagicMock()
	service.configState_getValues.return_value = {"client.opsi.test": {"clientconfig.smart_cache": [True]}}
	with (
		patch.object(config, "_config", deepcopy(config._config)),
		patch.object(config, "_config_file_mtime", 0.0),
		patch.object(state, "_state", {}),
		patch.object(state, "_stateFile", None),
	):
		config.set("global", "config_file", str(config_file))
		config.set("global", "state_file", str(state_file))
		config.set("global", "host_id", "client.opsi.test")
		config.getFromService(service)
		assert json.loads(state_file.read_text(encoding="utf-8"))["smart_cache_active"] is True
		assert state.get("existing") == "preserved"
		config.updateConfigFile(force=True)
		content = config_file.read_text(encoding="utf-8")
		assert not any(line.startswith("smart_cache_active =") for line in content.splitlines())
		state._state = {}
		state.start()
		assert state.get("smart_cache_active", False) is True
		service.configState_getValues.return_value = {"client.opsi.test": {"clientconfig.smart_cache": [False]}}
		config.getFromService(service)
		assert json.loads(state_file.read_text(encoding="utf-8"))["smart_cache_active"] is False


@pytest.mark.parametrize("enabled", [True, False, None])
def test_smart_cache_uses_clientconfig_service_state(tmp_path: Path, enabled: bool | None) -> None:
	service = MagicMock()
	states = {"opsiclientd.cache_service.smart_cache_active": [not enabled]}
	if enabled is not None:
		states["clientconfig.smart_cache"] = [enabled]
	service.configState_getValues.return_value = {"client.opsi.test": states}
	state = State()
	with (
		patch.object(config, "_config", deepcopy(config._config)),
		patch.object(state, "_state", {}),
		patch.object(state, "_stateFile", None),
	):
		config.set("global", "host_id", "client.opsi.test")
		config.set("global", "state_file", str(tmp_path / "state.json"))
		config.getFromService(service)
		assert state.get("smart_cache_active", False) is bool(enabled)
	service.configState_getValues.assert_called_once()
	assert "clientconfig.smart_cache" in service.configState_getValues.call_args.kwargs["config_ids"]


def test_startup_reads_configured_state_file(tmp_path: Path) -> None:
	class StopStartup(BaseException):
		pass

	state_file = tmp_path / "configured-state.json"
	state_file.write_text('{"smart_cache_active": true}', encoding="utf-8")
	config_file = tmp_path / "opsiclientd.conf"
	config_file.write_text(f"[global]\nstate_file = {state_file}\n", encoding="utf-8")
	state = State()
	with (
		patch.object(config, "_config", deepcopy(config._config)),
		patch.object(config, "_config_file_mtime", 0.0),
		patch.object(state, "_state", {}),
		patch.object(state, "_stateFile", None),
		patch("opsiclientd.Opsiclientd.ensure_not_already_running"),
		patch("opsiclientd.Opsiclientd.timeline.start", side_effect=StopStartup),
	):
		config.set("global", "config_file", str(config_file))
		config.set("global", "state_file", str(tmp_path / "default-state.json"))
		with pytest.raises(StopStartup):
			Opsiclientd.__new__(Opsiclientd)._run()
		assert state.get("smart_cache_active", False) is True
		assert state._stateFile is not None
		assert Path(state._stateFile) == state_file


def test_parser_accepts_log_file(monkeypatch: pytest.MonkeyPatch) -> None:
	monkeypatch.setattr(sys, "argv", ["opsiclientd", "--log-level", "6", "--log-file", "/tmp/opsiclientd.log", "setup"])
	args = parser.parse_args()
	assert args.logLevel == 6
	assert args.logFile == "/tmp/opsiclientd.log"
	assert args.action == "setup"


def test_update_config_file(tmp_path: Path, default_config: Config) -> None:  # noqa
	conf_file = config.get("global", "config_file")
	tmp_conf_file = tmp_path / "opsiclientd.conf"
	shutil.copy(conf_file, tmp_conf_file)
	content = tmp_conf_file.read_text(encoding="utf-8")
	content = content.replace("[global]\n", "[global]\nold_option_to_remove = value")
	tmp_conf_file.write_text(content, encoding="utf-8")

	mtime = tmp_conf_file.stat().st_mtime
	config.set("global", "config_file", str(tmp_conf_file))
	try:
		config.set("global", "max_log_size", 6)
		config.set("event_test", "test_find_me", True)
		config.updateConfigFile()
		# changed by another program
		assert tmp_conf_file.stat().st_mtime == mtime

		config.updateConfigFile(force=True)
		assert tmp_conf_file.stat().st_mtime != mtime
		content = tmp_conf_file.read_text(encoding="utf-8")
		assert "max_log_size = 6" in content
		assert "test_find_me = true" in content
		assert "old_option_to_remove" not in content
	finally:
		config.set("global", "config_file", conf_file)
		config.set("global", "config_file", conf_file)


def test_set_logs_info_only_when_value_changes(default_config: Config) -> None:  # noqa
	records: list[logging.LogRecord] = []

	class RecordingHandler(logging.Handler):
		def emit(self, record: logging.LogRecord) -> None:
			records.append(record)

	handler = RecordingHandler()
	previous_level = logger.level
	logger.addHandler(handler)
	logger.setLevel(LOG_DEBUG)
	try:
		assert config.set("event_test_log", "super", "default") is True
		assert [r.levelno for r in records if "event_test_log.super" in r.getMessage()] == [INFO]

		records.clear()
		assert config.set("event_test_log", "super", "default") is False
		assert [r.levelno for r in records if "event_test_log.super" in r.getMessage()] == [DEBUG]

		records.clear()
		assert config.set("event_test_log", "super", "other") is True
		assert [r.levelno for r in records if "event_test_log.super" in r.getMessage()] == [INFO]
	finally:
		logger.removeHandler(handler)
		logger.setLevel(previous_level)
		config._config.pop("event_test_log", None)
