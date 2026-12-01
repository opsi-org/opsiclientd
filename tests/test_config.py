# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
test_config
"""

import logging
import shutil
import socket
import sys
from ipaddress import ip_address
from pathlib import Path

import pytest
from opsi.logging import DEBUG, INFO, LOG_DEBUG, logger
from opsi.system.network._network import NetworkInfo, NetworkInterface, NetworkRoute

from opsiclientd import parser
from opsiclientd.Config import (
	Config,
	DefaultNetworkConfig,
	NoConfigOptionFoundException,
	SectionNotFoundException,
	get_default_network_config,
)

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
