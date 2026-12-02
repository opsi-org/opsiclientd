# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from __future__ import annotations

import json
from typing import TYPE_CHECKING
from urllib.parse import quote, urlsplit

from fastapi import APIRouter, FastAPI, Request, status
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from opsi.exception import OpsiServiceError
from opsi.logging import get_logger

from opsiclientd.Config import Config
from opsiclientd.OpsiService import PermanentServiceConnection
from opsiclientd.webserver.application import INTERFACE_PAGE, get_opsiclientd
from opsiclientd.webserver.rpc.control import get_kiosk_control_interface
from opsiclientd.webserver.rpc.jsonrpc import process_request

if TYPE_CHECKING:
	from opsiclientd.Opsiclientd import Opsiclientd

logger = get_logger()
config = Config()
jsonrpc_router = APIRouter()
webkiosk_router = APIRouter()
interface_router = APIRouter()
WEBKIOSK_UNAVAILABLE_HTML = (
	"<!doctype html><title>OPSI-Web-Kiosk unavailable</title>"
	"<h1>OPSI-Web-Kiosk unavailable</h1>"
	"<p>The kiosk could not be started. Check the opsi server connection and try again later.</p>"
)


def get_webkiosk_launch_url(opsiclientd: Opsiclientd) -> str:
	"""Request a one-use kiosk ticket and construct its same-server launch URL."""
	try:
		service_client = PermanentServiceConnection(opsiclientd).main_service_client
		base_url = service_client.base_url
		server_url = urlsplit(base_url)
	except (TypeError, ValueError) as err:
		raise RuntimeError("Invalid opsi service URL") from err
	if server_url.scheme.lower() != "https" or not server_url.netloc:
		raise RuntimeError("The opsi service URL must use HTTPS to launch the kiosk")

	response = service_client.post(
		"/addons/webkiosk/ticket",
		headers={"Content-Type": "application/json"},
		connect_timeout=3,
		read_timeout=10,
	)
	try:
		payload = json.loads(response.content)
	except (TypeError, ValueError) as err:
		raise RuntimeError("Invalid Web Kiosk ticket response from opsiconfd") from err
	if not isinstance(payload, dict) or not isinstance(payload.get("ticket"), str) or not payload["ticket"]:
		raise RuntimeError("Invalid Web Kiosk ticket response from opsiconfd")

	return f"{server_url.scheme}://{server_url.netloc}/addons/webkiosk/app/#ticket={quote(payload['ticket'], safe='')}"


@interface_router.get("/")
def index_page() -> HTMLResponse:
	interface = get_kiosk_control_interface(get_opsiclientd())

	methods = {}
	for method_name, meth_if in interface.get_interface().items():
		methods[method_name] = meth_if.params

	return HTMLResponse(
		INTERFACE_PAGE
		% {
			"title": "opsiclientd kiosk interface page",
			"jsonrpc_path": "/kiosk",
			"methods": json.dumps(methods),
		}
	)


@jsonrpc_router.head("")
async def jsonrpc_head() -> Response:
	return Response()


@jsonrpc_router.get("")
@jsonrpc_router.post("")
@jsonrpc_router.get("{any:path}")
@jsonrpc_router.post("{any:path}")
async def jsonrpc(request: Request, response: Response) -> Response:
	return await process_request(interface=get_kiosk_control_interface(get_opsiclientd()), request=request, response=response)


@webkiosk_router.get("/launch")
def webkiosk_launch(request: Request) -> Response:
	if (
		request.headers.get("sec-fetch-mode") != "navigate"
		or request.headers.get("sec-fetch-dest") != "document"
		or request.headers.get("sec-fetch-site") not in {"none", "same-origin"}
	):
		return Response(status_code=status.HTTP_403_FORBIDDEN, headers={"Cache-Control": "no-store"})
	try:
		launch_url = get_webkiosk_launch_url(get_opsiclientd())
	except (RuntimeError, OpsiServiceError):
		logger.exception("Unable to create Web Kiosk launch URL")
		return HTMLResponse(
			WEBKIOSK_UNAVAILABLE_HTML,
			status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
			headers={"Cache-Control": "no-store"},
		)
	return RedirectResponse(
		launch_url,
		status_code=status.HTTP_303_SEE_OTHER,
		headers={"Cache-Control": "no-store"},
	)


def setup(app: FastAPI) -> None:
	app.include_router(interface_router, prefix="/interface/kiosk")
	app.include_router(jsonrpc_router, prefix="/kiosk")
	app.include_router(webkiosk_router, prefix="/webkiosk")
