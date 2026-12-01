# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
test_control_server
"""

from __future__ import annotations

import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import mock_open, patch

import pytest
import requests
from httpx import HTTPStatusError
from opsi.exception import OpsiServiceConnectionError, OpsiServicePermissionError
from opsi.logging import LOG_INFO, use_logging_config
from opsi.opsi.service.model.object import ProductOnClient, serialize
from opsi.system.info import is_macos
from starlette.websockets import WebSocketDisconnect

from opsiclientd import __version__
from opsiclientd.Events.Utilities.Configs import getEventConfigs
from opsiclientd.Events.Utilities.Generators import createEventGenerators
from opsiclientd.Opsiclientd import Opsiclientd
from opsiclientd.webserver.application.kiosk import (
	get_webkiosk_launch_url,
)
from opsiclientd.webserver.application.log_viewer import LogReaderThread
from opsiclientd.webserver.application.middleware import REDIRECTS, is_local_kiosk_path, unauthenticated_access_allowed
from opsiclientd.webserver.rpc.control import ControlInterface, get_cache_service_interface

from .utils import Config, OpsiclientdTestClient, default_config, get_test_client, opsiclientd_auth, opsiclientd_url, test_client  # noqa


def test_fire_event(default_config: Config) -> None:  # noqa
	ocd = Opsiclientd()
	createEventGenerators(ocd)
	getEventConfigs()
	controlServer = ControlInterface(ocd)
	controlServer.fireEvent("on_demand")


def test_firing_unknown_event_raises_error() -> None:
	controlServer = ControlInterface(Opsiclientd())
	with pytest.raises(ValueError):
		controlServer.fireEvent("foobar")


@pytest.mark.parametrize(
	"trigger, via_rpc, expected",
	(
		(None, False, True),
		("shutdown", True, True),
		("reboot", True, True),
		("shutdown", False, False),
		("reboot", False, False),
	),
)
def test_run_on_shutdown(trigger: str | None, via_rpc: bool, expected: bool) -> None:
	ocd = Opsiclientd()
	control_interface = ControlInterface(ocd)
	event_configs = {"on_shutdown": {"name": "on_shutdown", "active": True}}

	with (
		patch("opsiclientd.Opsiclientd.System") as system,
		patch("opsiclientd.Opsiclientd.notify_posix_terminals"),
		patch("opsiclientd.webserver.rpc.control.getEventConfigs", return_value=event_configs),
		patch("opsiclientd.webserver.rpc.control.time.sleep"),
		patch.object(ControlInterface, "isInstallationPending", return_value=False),
		patch.object(ControlInterface, "isEventRunning", return_value=False),
		patch.object(ControlInterface, "fireEvent") as fire_event,
	):
		if trigger == "shutdown":
			if via_rpc:
				control_interface.shutdown()
			else:
				ocd.shutdownMachine(0)
			system.shutdown.assert_called_once()
		elif trigger == "reboot":
			if via_rpc:
				control_interface.reboot()
			else:
				ocd.rebootMachine(0)
			system.reboot.assert_called_once()

		assert control_interface.runOnShutdown() is expected
		if expected:
			fire_event.assert_called_once_with("on_shutdown")
		else:
			fire_event.assert_not_called()


def test_redirect(test_client: OpsiclientdTestClient) -> None:  # noqa
	with test_client as client:
		for path, redirect in REDIRECTS.items():
			response = client.get(path, follow_redirects=False)
			assert response.status_code == 301
			assert response.headers["location"] == redirect


def test_webkiosk_launch_redirect(test_client: OpsiclientdTestClient) -> None:  # noqa
	with (
		patch(
			"opsiclientd.webserver.application.kiosk.get_webkiosk_launch_url",
			return_value="https://opsi.example.test/addons/webkiosk/app/#ticket=once",
		) as get_launch_url,
		test_client as client,
	):
		headers = {
			"Host": "localhost:4441",
			"Sec-Fetch-Site": "same-origin",
			"Sec-Fetch-Mode": "navigate",
			"Sec-Fetch-Dest": "document",
		}
		response = client.get("/webkiosk/launch", headers=headers, follow_redirects=False)
		assert response.status_code == 303
		assert response.headers["cache-control"] == "no-store"
		assert response.headers["location"] == "https://opsi.example.test/addons/webkiosk/app/#ticket=once"
		repeated_response = client.get("/webkiosk/launch", headers=headers, follow_redirects=False)
		assert repeated_response.status_code == 303
		assert get_launch_url.call_count == 2


@pytest.mark.parametrize(
	"fetch_headers",
	(
		{"Sec-Fetch-Mode": "cors", "Sec-Fetch-Dest": "empty"},
		{"Sec-Fetch-Mode": "no-cors", "Sec-Fetch-Dest": "image"},
		{"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "iframe"},
		{"Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document", "Sec-Fetch-Site": "cross-site"},
		{},
	),
)
def test_webkiosk_launch_rejects_non_document_requests(
	fetch_headers: dict[str, str],
) -> None:
	with (
		patch("opsiclientd.webserver.application.kiosk.get_webkiosk_launch_url") as get_launch_url,
		get_test_client() as client,
	):
		response = client.get(
			"/webkiosk/launch",
			headers={"Host": "localhost:4441", **fetch_headers},
			follow_redirects=False,
		)
		assert response.status_code == 403
		assert response.headers["cache-control"] == "no-store"
		get_launch_url.assert_not_called()


@pytest.mark.parametrize(
	"failure",
	(
		RuntimeError("invalid response or missing addon"),
		OpsiServiceConnectionError("server unavailable"),
		OpsiServicePermissionError("opsiconfd returned 403"),
	),
)
def test_webkiosk_launch_failure_returns_html(test_client: OpsiclientdTestClient, failure: Exception) -> None:  # noqa
	with (
		patch(
			"opsiclientd.webserver.application.kiosk.get_webkiosk_launch_url",
			side_effect=failure,
		),
		test_client as client,
	):
		response = client.get(
			"/webkiosk/launch",
			headers={
				"Host": "localhost:4441",
				"Sec-Fetch-Site": "same-origin",
				"Sec-Fetch-Mode": "navigate",
				"Sec-Fetch-Dest": "document",
			},
		)
		assert response.status_code == 503
		assert response.headers["content-type"].startswith("text/html")
		assert response.headers["cache-control"] == "no-store"
		assert "OPSI-Web-Kiosk unavailable" in response.text


@pytest.mark.parametrize(("kiosk_enabled", "expected"), [(True, True), (False, False)])
def test_index_kiosk_link_follows_feature_setting(test_client: OpsiclientdTestClient, kiosk_enabled: bool, expected: bool) -> None:  # noqa: F811
	def config_value(section: str, key: str) -> str | bool:
		if (section, key) == ("control_server", "kiosk_api_active"):
			return kiosk_enabled
		if (section, key) == ("global", "host_id"):
			return "test-client.opsi.test"
		raise AssertionError(f"Unexpected config lookup: {section}.{key}")

	with (
		patch("opsiclientd.webserver.application.index.config.get", side_effect=config_value),
		test_client as client,
	):
		html = client.get("/").text
		assert ("/webkiosk/launch" in html) is expected
		if expected:
			assert 'href="/webkiosk/launch"' in html


def test_auth_direct(test_client: OpsiclientdTestClient, opsiclientd_auth: tuple[str, str]) -> None:  # noqa
	# Session.last_used is truncated to whole seconds, so a session can expire up to
	# one second early. Keep the lifetime large enough to not flake on slow CI runners.
	session_lifetime = 5
	with patch("opsiclientd.webserver.application.middleware.SESSION_LIFETIME", session_lifetime):
		test_client.set_client_address("1.2.3.4", 12321)
		with test_client as client:
			response = client.get("/")
			assert response.status_code == 401

			response = client.get("/", auth=opsiclientd_auth)
			assert response.status_code == 200
			session_id = response.headers["set-cookie"].split(";")[0].split("=")[1].strip()
			assert len(session_id) == 32

			response = client.get("/")
			assert response.status_code == 200
			assert session_id == response.headers["set-cookie"].split(";")[0].split("=")[1].strip()

			client.reset_cookies()

			response = client.get("/")
			assert response.status_code == 401
			# New session
			assert session_id != response.headers["set-cookie"].split(";")[0].split("=")[1].strip()

			response = client.get("/", auth=("not", "valid"))
			assert response.status_code == 401

			response = client.get("/", auth=opsiclientd_auth)
			assert response.status_code == 200

			response = client.get("/")
			assert response.status_code == 200

			time.sleep(session_lifetime + 1)

			response = client.get("/")
			# Session expired
			assert response.status_code == 401


def test_max_authentication_failures(test_client: OpsiclientdTestClient) -> None:  # noqa
	max_authentication_failures = 3
	client_block_time = 3
	test_client.set_client_address("1.2.3.4", 12345)
	with (
		patch("opsiclientd.webserver.application.middleware.CLIENT_BLOCK_TIME", client_block_time),
		patch("opsiclientd.webserver.application.middleware.BaseMiddleware._max_authentication_failures", max_authentication_failures),
		test_client as client,
	):
		max_authentication_failures = 3
		auth = ("", "12345678901234567890123456789012")
		headers = {"x-forwarded-for": "2.2.2.2"}
		for _ in range(max_authentication_failures):
			response = client.get("/", auth=auth, headers=headers)
			assert response.status_code == 401
			assert "Authentication error" in response.text

		response = client.get("/", auth=auth, headers=headers)
		assert response.status_code == 403
		assert response.text == "Client '1.2.3.4' is blocked"

		response = client.get("/", auth=auth, headers=headers)
		assert response.status_code == 403
		assert response.text == "Client '1.2.3.4' is blocked"

		time.sleep(client_block_time + 1)

		response = client.get("/", auth=auth, headers=headers)
		assert response.status_code == 401
		assert "Authentication error" in response.text


def test_auth_proxy(test_client: OpsiclientdTestClient, opsiclientd_auth: tuple[str, str]) -> None:  # noqa
	test_client.set_client_address("1.2.3.4", 12345)
	with test_client as client:
		response = client.get("/", headers={"x-forwarded-for": "127.0.0.1"})
		assert response.status_code == 401

		response = client.get("/", auth=opsiclientd_auth)
		assert response.status_code == 200


def test_log_viewer_auth(test_client: OpsiclientdTestClient, opsiclientd_auth: tuple[str, str]) -> None:  # noqa
	with test_client as client:
		response = client.get("/log_viewer", headers={"x-forwarded-for": "127.0.0.1"})
		assert response.status_code == 401

		with pytest.raises(WebSocketDisconnect) as exc_info, client.websocket_connect("/log_viewer/ws"):
			pass
		assert exc_info.value.code == 1008
		assert exc_info.value.reason == "Authorization header missing"

		response = client.get("/log_viewer", auth=opsiclientd_auth)
		assert response.status_code == 200
		cookie = next(iter(client.cookies.jar))
		with client.websocket_connect("/log_viewer/ws", headers={"Cookie": f"{cookie.name}={cookie.value}"}):
			pass


def test_kiosk_auth(default_config: Config, test_client: OpsiclientdTestClient) -> None:  # noqa
	max_authentication_failures = 2
	# Kiosk allows connection from 127.0.0.1 without auth
	with (
		test_client as client,
		patch("opsiclientd.webserver.application.middleware.BaseMiddleware._max_authentication_failures", max_authentication_failures),
	):
		for _ in range(max_authentication_failures + 1):  # repeat to check against blocked client
			response = client.jsonrpc20(path="/kiosk", method="getClientId", params=[], id="1")
			assert "error" not in response
			assert response["result"] == default_config.get("global", "host_id")

		test_client.set_client_address("1.2.3.4", 12345)
		with pytest.raises(HTTPStatusError, match="401 Unauthorized"):
			client.jsonrpc20(path="/kiosk", method="getClientId", params=[], id="1", headers={"x-forwarded-for": "127.0.0.1"})


def test_get_web_kiosk_launch_url_uses_ticket_from_main_service() -> None:
	class FakeServiceClient:
		base_url = "https://opsi.example.test:4447"
		response_content = b'{"ticket": "single-use /+"}'

		def post(
			self,
			path: str,
			*,
			headers: dict[str, str],
			connect_timeout: float | None = None,
			read_timeout: float | None = None,
		) -> Any:
			assert path == "/addons/webkiosk/ticket"
			assert headers == {"Content-Type": "application/json"}
			assert connect_timeout == 3
			assert read_timeout == 10
			return type(
				"Response",
				(),
				{
					"content": self.response_content,
					"status_code": 200,
					"headers": {},
				},
			)()

	connection = type(
		"Connection",
		(),
		{
			"service_client": type(
				"TemporaryServiceClient",
				(),
				{"base_url": "https://127.0.0.1:4441"},
			)(),
			"main_service_client": FakeServiceClient(),
		},
	)()
	with patch(
		"opsiclientd.webserver.application.kiosk.PermanentServiceConnection",
		return_value=connection,
	):
		assert get_webkiosk_launch_url(Opsiclientd()) == ("https://opsi.example.test:4447/addons/webkiosk/app/#ticket=single-use%20%2F%2B")


@pytest.mark.parametrize("response_content", (b"not-json", b"[]", b"{}", b'{"ticket": ""}', b'{"ticket": 42}'))
def test_get_web_kiosk_launch_url_rejects_invalid_ticket(response_content: bytes) -> None:
	class FakeServiceClient:
		base_url = "https://opsi.example.test:4447"

		def post(
			self,
			path: str,
			*,
			headers: dict[str, str],
			connect_timeout: float | None = None,
			read_timeout: float | None = None,
		) -> Any:
			assert connect_timeout == 3
			assert read_timeout == 10
			return type(
				"Response",
				(),
				{
					"content": response_content,
					"status_code": 200,
					"headers": {},
				},
			)()

	connection = type("Connection", (), {"main_service_client": FakeServiceClient()})()
	with (
		patch("opsiclientd.webserver.application.kiosk.PermanentServiceConnection", return_value=connection),
		pytest.raises(RuntimeError, match="Invalid Web Kiosk ticket response"),
	):
		get_webkiosk_launch_url(Opsiclientd())


def test_get_web_kiosk_launch_url_requires_https() -> None:
	class FakeServiceClient:
		base_url = "http://opsi.example.test:4447"

	connection = type("Connection", (), {"main_service_client": FakeServiceClient()})()
	with (
		patch("opsiclientd.webserver.application.kiosk.PermanentServiceConnection", return_value=connection),
		pytest.raises(RuntimeError, match="must use HTTPS"),
	):
		get_webkiosk_launch_url(Opsiclientd())


@pytest.mark.parametrize("path", ("/webkiosk", "/webkiosk/launch"))
def test_local_kiosk_paths_require_loopback_and_local_host(path: str, test_client: OpsiclientdTestClient) -> None:  # noqa: F811
	assert is_local_kiosk_path(path)
	with test_client as client:
		test_client.set_client_address("127.0.0.1", 1234)
		response = client.get(path, headers={"Host": "attacker.example"})
		assert response.status_code == 403

		test_client.set_client_address("1.2.3.4", 1234)
		assert not unauthenticated_access_allowed({"client": ("1.2.3.4", 1234), "path": path})
		response = client.get(path, headers={"Host": "localhost:4441"})
		assert response.status_code == 401


def test_headers(test_client: OpsiclientdTestClient, opsiclientd_auth: tuple[str, str]) -> None:  # noqa
	with test_client as client:
		test_client.auth = opsiclientd_auth
		response = client.get("/")
		assert response.headers["server"] == f"opsiclientd {__version__}"

		server_date = response.headers["date"]
		assert server_date.endswith(" UTC")
		server_dt = datetime.strptime(server_date, "%a, %d %b %Y %H:%M:%S %Z").replace(tzinfo=UTC)
		now = datetime.now(tz=UTC)
		assert abs((now - server_dt).total_seconds()) < 2

		server_timestamp = int(response.headers["x-date-unix-timestamp"])
		assert abs(now.timestamp() - server_timestamp) < 2

		time.sleep(1)

		res = test_client.get("/")
		server_date = res.headers["date"]
		server_dt = datetime.strptime(server_date, "%a, %d %b %Y %H:%M:%S %Z").replace(tzinfo=UTC)
		assert now < server_dt

		response = client.get("/rpc")
		assert response.headers["server"] == "opsiclientd config cache service 4.3.0.0"


def test_control_jsonrpc(test_client: OpsiclientdTestClient, opsiclientd_auth: tuple[str, str]) -> None:  # noqa
	with test_client as client:
		with pytest.raises(HTTPStatusError, match="401 Unauthorized"):
			client.jsonrpc20(path="/opsiclientd", method="noop", params=["x"], id="1")

		test_client.auth = opsiclientd_auth
		response = client.jsonrpc20(path="/opsiclientd", method="noop", params=["x"], id="2")
		assert "error" not in response
		assert response["result"] is None
		assert response["id"] == "2"

		response = client.jsonrpc20(path="/opsiclientd", method="uptime", params=[], id="3")
		assert "error" not in response
		assert int(response["result"]) >= 0
		assert response["id"] == "3"


@pytest.mark.opsiclientd_running
def test_concurrency(opsiclientd_url: str, opsiclientd_auth: tuple[str, str]) -> None:  # noqa
	if is_macos():
		# TODO: 401 on macOS
		pytest.skip("Concurrency test is not supported on macOS")

	rpcs = [
		{"id": 1, "method": "execute", "params": ["sleep 3; echo ok", True]},
		{"id": 2, "method": "execute", "params": ["sleep 4; echo ok", True]},
		{"id": 3, "method": "invalid", "params": []},
		{"id": 4, "method": "log_read", "params": []},
		{"id": 5, "method": "getConfig", "params": []},
	]

	def run_rpc(rpc: dict[str, Any]) -> None:
		thread = threading.current_thread()
		res = requests.post(f"{opsiclientd_url}/opsiclientd", auth=opsiclientd_auth, verify=False, json=rpc)
		thread.status_code = res.status_code  # ty: ignore[missing-attribute]
		thread.response = res.json()  # ty: ignore[missing-attribute]

	threads = []
	for rpc in rpcs:
		thread = threading.Thread(target=run_rpc, args=[rpc])
		threads.append(thread)
		thread.start()

	for thread in threads:
		thread.join()
		assert thread.status_code == 200  # ty: ignore[missing-attribute]
		response = thread.response  # ty: ignore[missing-attribute]
		if response["id"] == 3:
			assert response["error"] is not None
		else:
			assert response["error"] is None
		if response["id"] in (1, 2):
			assert "ok" in response["result"]


def test_log_reader_start_position(tmp_path: Path) -> None:
	log_lines = 20
	for num_tail_records in (5, 10, 19, 20, 21):
		log_file = tmp_path / "opsiclientd.log"
		with open(log_file, "w", encoding="utf-8", errors="replace") as file:
			file.writelines(
				f"[5] [2021-01-02 11:12:13.456] [opsiclientd] log line {idx + 1}   (opsiclientd.py:123)\n" for idx in range(log_lines)
			)

		lrt = LogReaderThread(filename=log_file, loop=None, websocket=None, num_tail_records=num_tail_records)  # ty: ignore
		start_position = lrt._get_start_position()

		with open(log_file, "r", encoding="utf-8", errors="replace") as file:
			file.seek(start_position)
			data = file.read()
			assert data.startswith("[5]")
			lines = data.count("\n")
			print(f"{lines=}, {num_tail_records=}, {log_lines=}")
			assert lines == num_tail_records if log_lines > num_tail_records else log_lines


def test_cache_service_interface(default_config: Config, tmp_path: Path) -> None:  # noqa
	default_config.set("cache_service", "extension_config_dir", str(tmp_path))
	ocd = Opsiclientd()
	with ocd.runCacheService(allow_fail=False):
		backend = get_cache_service_interface(ocd)
		interface = backend.get_interface()
		assert "backend_info" in interface
		assert "accessControl_authenticated" in interface
		assert "productOnClient_generateSequence" in interface
		assert "productOnClient_getObjectsWithSequence" in interface
		backend.productOnClient_getObjectsWithSequence()  # ty: ignore[missing-attribute]
		assert hasattr(backend, "config_getObjects")  # not explicitely added to interface


def test_cache_service_jsonrpc(default_config: Config, tmp_path: Path, opsiclientd_auth: tuple[str, str]) -> None:  # noqa
	default_config.set("cache_service", "extension_config_dir", str(tmp_path))
	ocd = Opsiclientd()
	with ocd.runCacheService(allow_fail=False), get_test_client(ocd) as client:
		with pytest.raises(HTTPStatusError, match="401 Unauthorized"):
			client.jsonrpc20(path="/rpc", method="backend_info", params=[], id=1)

		client.auth = opsiclientd_auth
		pocs = [
			ProductOnClient(productId="product1", productType="LocalbootProduct", clientId="client1.opsi.test"),
			ProductOnClient(productId="product2", productType="LocalbootProduct", clientId="client1.opsi.test"),
		]
		start = time.time()
		for rpc_id in range(9, 21):
			client.jsonrpc20(path="/rpc", method="productOnClient_createObjects", params=[serialize(pocs)], id=rpc_id)
		duration = time.time() - start
		print(f"Duration: {duration:.2f} seconds")
		assert duration < 3

		response = client.jsonrpc20(path="/rpc", method="productOnClient_generateSequence", params=[serialize(pocs)], id=101)
		print(response)
		assert "error" not in response
		assert response["id"] == 101

		response = client.jsonrpc20(path="/rpc", method="productOnClient_getObjectsWithSequence", params=[], id=102)


def test_upload(test_client: OpsiclientdTestClient, opsiclientd_auth: tuple[str, str]) -> None:  # noqa
	data_received = b""
	data = b"test data" * 50_000

	def self_update_from_file(self: Opsiclientd, filename: str | Path) -> None:
		nonlocal data_received
		data_received = Path(filename).read_bytes()

	with patch("opsiclientd.Opsiclientd.Opsiclientd.self_update_from_file", self_update_from_file), test_client as client:
		test_client.auth = opsiclientd_auth
		response = client.post("/upload/update/opsiclientd", files={"file": ("opsiclientd.tar.gz", data)})
		assert response.status_code == 200
		assert response.text == '"ok"'
		assert data == data_received


def test_download(test_client: OpsiclientdTestClient, opsiclientd_auth: tuple[str, str]) -> None:  # noqa
	if is_macos():
		# TODO: PermissionError: [Errno 13] Permission denied: '/var/local/share/opsi-client-agent/files/logs-opsiclientd...
		pytest.skip("Download test is not supported on macOS")

	orig_collectLogfiles = Opsiclientd.collectLogfiles
	params_received = []

	def collectLogfiles(
		self: Opsiclientd, types: list[str] | None = None, max_age_days: int | None = None, timeline_db: bool = True
	) -> Path:
		nonlocal params_received
		params_received.append([types, max_age_days, timeline_db])
		return orig_collectLogfiles(self, types=types, max_age_days=max_age_days, timeline_db=timeline_db)

	with patch("opsiclientd.Opsiclientd.Opsiclientd.collectLogfiles", collectLogfiles):
		test_client.auth = opsiclientd_auth
		with test_client as client:
			response = client.get("/download/logs")
			assert response.status_code == 200
			assert response.headers["content-type"] in ("application/zip", "application/x-zip-compressed")
			assert int(response.headers["content-length"]) > 0
			assert params_received[0] == [None, None, True]

			response = client.get("/download/logs", params={"types": ["opsiclientd", "opsi-script"], "max_age_days": 10})
			assert response.status_code == 200
			assert response.headers["content-type"] in ("application/zip", "application/x-zip-compressed")
			assert int(response.headers["content-length"]) > 0
			assert params_received[1] == [["opsiclientd", "opsi-script"], 10, True]


def test_run_opsiscript_content(opsiclientd_auth: tuple[str, str]) -> None:  # noqa
	ocd = Opsiclientd()
	with ocd.runCacheService(allow_fail=False), get_test_client(ocd) as client:
		with pytest.raises(HTTPStatusError, match="401 Unauthorized"):
			client.jsonrpc20(path="/opsiclientd", method="backend_info", params=[], id=1)

		client.auth = opsiclientd_auth
		params = {
			"script_content": '[Actions]\\nMessage \\"Hello, World!\\"\\nMessage \\"This is a multi-line opsi script.\\"',
		}

		class MockProcess:
			exit_code = 0

			def get_stdout_text(self) -> str:
				return "Mocked stdout"

			def get_stderr_text(self) -> str:
				return "Mocked stderr"

		with (
			use_logging_config(stderr_level=LOG_INFO),
			patch("opsiclientd.webserver.rpc.control.run_command", return_value=MockProcess()),
			patch("opsiclientd.webserver.rpc.control.run_script", return_value=MockProcess()),
			patch("builtins.open", mock_open(read_data="[1] Mocked log content")),
		):
			response = client.jsonrpc20(path="/opsiclientd", method="runOpsiScriptContent", params=params, id=2)
		assert "error" not in response
		assert response["id"] == 2
