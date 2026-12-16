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
import socket
import sys
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from copy import deepcopy
from ipaddress import ip_address
from pathlib import Path
from typing import Literal
from unittest.mock import MagicMock, patch

import pytest
from opsi.logging import DEBUG, INFO, LOG_DEBUG, logger
from opsi.opsi.service.model.type import Architecture
from opsi.system.network._network import NetworkInfo, NetworkInterface, NetworkRoute

from opsiclientd import parser
from opsiclientd.Config import (
	Config,
	DefaultNetworkConfig,
	NoConfigOptionFoundException,
	SectionNotFoundException,
	get_default_network_config,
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
	assert "clientconfig.*" in service.configState_getValues.call_args.kwargs["config_ids"]


@pytest.mark.parametrize(
	"states, expected",
	[
		({"clientconfig.wan_vpn": [True]}, (True, False)),
		# Legacy configs are used as fallback
		(
			{
				"clientconfig.wan_vpn": [False],
				"opsiclientd.event_timer.active": [True],
				"opsiclientd.event_gui_startup.active": [False],
				"opsiclientd.event_gui_startup{user_logged_in}.active": [False],
			},
			(True, False),
		),
		({"clientconfig.wan_vpn": [False]}, (False, True)),
		({}, (False, True)),
	],
)
def test_wan_vpn_clientconfig(tmp_path: Path, states: dict[str, list[bool]], expected: tuple[bool, bool]) -> None:
	service = MagicMock()
	service.configState_getValues.return_value = {"client.opsi.test": states}
	state = State()
	with (
		patch.object(config, "_config", deepcopy(config._config)),
		patch.object(state, "_state", {}),
		patch.object(state, "_stateFile", None),
	):
		config.set("global", "host_id", "client.opsi.test")
		config.set("global", "state_file", str(tmp_path / "state.json"))
		config.set("event_timer", "active", False)
		config.set("event_gui_startup{user_logged_in}", "active", True)
		config.getFromService(service)
		assert (config.get("event_timer", "active"), config.get("event_gui_startup{user_logged_in}", "active")) == expected
	assert "clientconfig.*" in service.configState_getValues.call_args.kwargs["config_ids"]


@pytest.mark.parametrize(
	"activated, action, expected",
	[
		# (reboot, process_actions, use_cached_config, use_cached_products) for user logged in and no user
		(True, "none", ((False, False, False, False), (False, False, False, False))),
		(True, "process", ((False, True, False, True), (False, True, False, True))),
		(True, "reboot", ((True, False, False, False), (False, True, False, True))),
		(False, None, ((True, False, False, False), (False, True, True, True))),
	],
)
def test_set_smart_cache_active_sync_completed(
	activated: bool, action: Literal["none", "process", "reboot"] | None, expected: tuple[tuple[bool, ...], tuple[bool, ...]]
) -> None:
	with patch.object(config, "_config", deepcopy(config._config)):
		config.setSmartCacheActive(activated, sync_completed_action=action)
		for precondition, values in zip(("{cache_ready_user_logged_in}", "{cache_ready}"), expected):
			section = f"event_sync_completed{precondition}"
			assert (
				tuple(config.get(section, opt) for opt in ("reboot", "process_actions", "use_cached_config", "use_cached_products"))
				== values
			)


@pytest.fixture
def opsi_script_config() -> Iterator[Config]:
	with patch.object(config, "_config", deepcopy(config._config)):
		config._config["action_processor"]["architecture"] = "auto"
		yield config


@contextmanager
def system(name: str, machine: str) -> Generator[None]:
	with (
		patch("opsiclientd.Config.RUNNING_ON_WINDOWS", name == "windows"),
		patch("opsiclientd.Config.RUNNING_ON_LINUX", name == "linux"),
		patch("opsiclientd.Config.RUNNING_ON_MACOS", name == "macos"),
		patch("platform.machine", return_value=machine),
	):
		yield


@pytest.mark.parametrize(
	"name, machine, expected",
	[
		("windows", "AMD64", "x86"),
		("windows", "ARM64", "x86"),
		("linux", "x86_64", "x64"),
		("macos", "arm64", "arm64"),
		("macos", "x86_64", "x64"),
	],
)
def test_opsi_script_architecture_auto(opsi_script_config: Config, name: str, machine: str, expected: str) -> None:
	assert opsi_script_config.get("action_processor", "architecture") == "auto"
	with system(name, machine), patch.object(Config, "_running_on_apple_silicon", return_value=machine == "arm64"):
		assert opsi_script_config.action_processor_architecture == expected
		assert opsi_script_config.default_action_processor_architecture == ("x86" if name == "windows" else "x64")


def test_opsi_script_architecture_auto_under_rosetta(opsi_script_config: Config) -> None:
	with system("macos", "x86_64"), patch.object(Config, "_running_on_apple_silicon", return_value=True):
		assert opsi_script_config.action_processor_architecture == "arm64"


def test_opsi_script_architecture_arm64_under_rosetta(opsi_script_config: Config) -> None:
	opsi_script_config._config["action_processor"]["architecture"] = "arm64"
	with system("macos", "x86_64"), patch.object(Config, "_running_on_apple_silicon", return_value=True):
		assert opsi_script_config.action_processor_architecture == "arm64"
	with system("macos", "x86_64"), patch.object(Config, "_running_on_apple_silicon", return_value=False):
		assert opsi_script_config.action_processor_architecture == "x64"


@pytest.mark.parametrize(
	"value, expected",
	[
		("x64", "x64"),
		(" X64 ", "x64"),
		("X86", "x86"),
		("ARM64", "arm64"),
		("auto", "auto"),
		("SysNative", "sysnative"),
		("arm", "auto"),
		("32", "auto"),
	],
)
def test_opsi_script_architecture_from_service(opsi_script_config: Config, value: str, expected: str) -> None:
	service = MagicMock()
	service.configState_getValues.return_value = {"client.opsi.test": {"opsi-script.architecture": [value]}}
	with patch("opsiclientd.State.State.initialize"), patch("opsiclientd.State.State.set"):
		opsi_script_config.set("global", "host_id", "client.opsi.test")
		opsi_script_config.getFromService(service)
	assert "opsi-script.architecture" in service.configState_getValues.call_args.kwargs["config_ids"]
	assert opsi_script_config.get("action_processor", "architecture") == expected


@pytest.mark.parametrize(
	"name, machine, requested, expected",
	[
		("windows", "AMD64", "x64", "x64"),
		("windows", "ARM64", "x64", "x64"),
		("windows", "x86", "x64", "x86"),
		("windows", "AMD64", "arm64", "x86"),
		("windows", "AMD64", "x86", "x86"),
		("macos", "arm64", "arm64", "arm64"),
		("macos", "arm64", "x64", "x64"),
		("macos", "x86_64", "arm64", "x64"),
		("macos", "arm64", "x86", "x64"),
		("linux", "aarch64", "arm64", "arm64"),
		("linux", "x86_64", "arm64", "x64"),
		("linux", "x86_64", "x86", "x64"),
	],
)
def test_opsi_script_architecture_depends_on_system(
	opsi_script_config: Config, name: str, machine: str, requested: str, expected: str
) -> None:
	opsi_script_config.set("action_processor", "architecture", requested)
	with system(name, machine):
		assert opsi_script_config.action_processor_architecture == expected


@pytest.mark.parametrize(
	"name, machine, apple_silicon, expected",
	[
		("windows", "AMD64", False, "x64"),
		("windows", "x86", False, "x86"),
		("windows", "ARM64", False, "x86"),
		("linux", "x86_64", False, "x64"),
		("linux", "aarch64", False, "arm64"),
		("linux", "i686", False, "x64"),
		("macos", "arm64", True, "arm64"),
		("macos", "x86_64", True, "arm64"),
		("macos", "x86_64", False, "x64"),
	],
)
def test_opsi_script_architecture_sysnative(
	opsi_script_config: Config, name: str, machine: str, apple_silicon: bool, expected: str
) -> None:
	opsi_script_config.set("action_processor", "architecture", "sysnative")
	with system(name, machine), patch.object(Config, "_running_on_apple_silicon", return_value=apple_silicon):
		assert opsi_script_config.action_processor_architecture == expected


@pytest.mark.parametrize(
	"remote_dir, architecture, expected",
	[
		("opsi-script\\windows\\x86", "x64", "opsi-script\\windows\\x64"),
		("opsi-script\\\\windows\\\\x86", "x64", "opsi-script\\\\windows\\\\x64"),
		("opsi-script/windows/x64/", "x86", "opsi-script/windows/x86/"),
		("opsi-script\\Windows\\X86", "x64", "opsi-script\\Windows\\x64"),
		("opsi-script/linux/x64", "arm64", "opsi-script/linux/arm64"),
		("opsi-script/macos/x64/opsi-script.app", "arm64", "opsi-script/macos/arm64/opsi-script.app"),
		("opsi-script\\custom\\x86", "x64", "opsi-script\\custom\\x86"),
		("opsi-script\\windows\\x86custom", "x64", "opsi-script\\windows\\x86custom"),
	],
)
def test_opsi_script_remote_dir_architecture(opsi_script_config: Config, remote_dir: str, architecture: str, expected: str) -> None:
	opsi_script_config._config["action_processor"]["remote_dir"] = remote_dir
	assert opsi_script_config.get_action_processor_remote_dir(Architecture(architecture)) == expected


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


def test_update_config_file_keeps_file_if_unchanged(tmp_path: Path, default_config: Config) -> None:  # noqa
	conf_file = config.get("global", "config_file")
	tmp_conf_file = tmp_path / "opsiclientd.conf"
	shutil.copy(conf_file, tmp_conf_file)
	config.set("global", "config_file", str(tmp_conf_file))
	try:
		config.updateConfigFile(force=True)
		content = tmp_conf_file.read_text(encoding="utf-8")
		mtime = tmp_conf_file.stat().st_mtime_ns

		config.updateConfigFile()
		assert tmp_conf_file.stat().st_mtime_ns == mtime
		assert tmp_conf_file.read_text(encoding="utf-8") == content
	finally:
		config.set("global", "config_file", conf_file)


def test_config_file_comments_and_case(tmp_path: Path, default_config: Config) -> None:  # noqa
	conf_file = config.get("global", "config_file")
	tmp_conf_file = tmp_path / "opsiclientd.conf"
	tmp_conf_file.write_text(
		"# top comment\n[Global]\n; comment of log_level\nLog_Level = 6\nlog_dir = /ignored\n\n[Event_Custom]\nActive = false\nmy_option = a=b\n",
		encoding="utf-8",
	)
	config.set("global", "config_file", str(tmp_conf_file))
	try:
		config.readConfigFile()
		assert config.get("global", "log_level") == 6
		assert config.get("global", "log_dir") != "/ignored"
		assert config.get("event_custom", "active") is False
		assert config.get("event_custom", "my_option") == "a=b"

		config.set("event_custom", "my_option", "changed")
		config.updateConfigFile(force=True)
		content = tmp_conf_file.read_text(encoding="utf-8")
		assert content.startswith("# top comment\n[Global]\n; comment of log_level\nLog_Level = 6\n")
		assert "[Event_Custom]" in content
		assert "my_option = changed" in content
		assert "[event_custom]" not in content
	finally:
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


def network_info(routes: list[NetworkRoute], interfaces: list[NetworkInterface]) -> NetworkInfo:
	return NetworkInfo(interfaces=interfaces, routes=routes)


def test_get_default_network_config(monkeypatch: pytest.MonkeyPatch) -> None:
	def route(family: int, name: str, gateway: str, is_default: bool = True) -> NetworkRoute:
		return NetworkRoute(family=family, interface_name=name, gateway=ip_address(gateway), is_default=is_default)

	def interface(family: int, name: str, address: str, netmask: str | None) -> NetworkInterface:
		return NetworkInterface(family=family, name=name, address=ip_address(address), netmask=ip_address(netmask) if netmask else None)

	info = network_info(
		routes=[
			route(socket.AF_INET6, "eth1", "fe80::1"),
			route(socket.AF_INET, "eth0", "192.168.1.1"),
			route(socket.AF_INET, "eth2", "10.0.0.1", False),
		],
		interfaces=[
			interface(socket.AF_INET, "eth2", "10.0.0.5", "255.0.0.0"),
			interface(socket.AF_INET6, "eth0", "fe80::2", None),
			interface(socket.AF_INET, "eth0", "192.168.1.20", "255.255.255.0"),
		],
	)
	# opsiclientd.Config is shadowed by the Config class in the package namespace
	monkeypatch.setattr(sys.modules["opsiclientd.Config"], "get_network_info", lambda **kwargs: info)
	assert get_default_network_config() == DefaultNetworkConfig(
		interface_name="eth0", ip_address="192.168.1.20", netmask="255.255.255.0", default_gateway="192.168.1.1"
	)

	info.routes.clear()
	with pytest.raises(RuntimeError, match="No default gateway"):
		get_default_network_config()

	info.routes.append(route(socket.AF_INET, "eth9", "192.168.9.1"))
	with pytest.raises(RuntimeError, match="No IPv4 address found for interface 'eth9'"):
		get_default_network_config()
