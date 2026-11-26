# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from contextlib import ExitStack
from pathlib import Path
from unittest.mock import MagicMock, PropertyMock, patch

import pytest

import opsiclientd.EventProcessing as event_processing
from opsiclientd.EventProcessing import EventProcessingThread


def event_processing_thread() -> EventProcessingThread:
	thread = EventProcessingThread.__new__(EventProcessingThread)
	thread._depotShareMounted = False
	thread._depotShareImpersonation = None
	thread.setStatusMessage = MagicMock()
	return thread


def patch_windows_smb_mount(
	stack: ExitStack, impersonation: MagicMock, mount_side_effect: Exception | None = None
) -> tuple[MagicMock, MagicMock, MagicMock]:
	stack.enter_context(patch.object(event_processing, "RUNNING_ON_WINDOWS", True))
	stack.enter_context(patch.object(event_processing, "RUNNING_ON_LINUX", False))
	stack.enter_context(patch.object(event_processing, "RUNNING_ON_DARWIN", False))
	stack.enter_context(patch.object(EventProcessingThread, "service_client", new_callable=PropertyMock, return_value=MagicMock()))
	stack.enter_context(patch.object(event_processing.config, "get", return_value="smb://depot.test.invalid/opsi_depot"))
	stack.enter_context(patch.object(event_processing.config, "getDepotserverCredentials", return_value=("DOMAIN\\pcpatch", "password")))
	stack.enter_context(patch.object(event_processing.config, "getDepotDrive", return_value="P:"))
	stack.enter_context(patch.object(event_processing.System, "setRegistryValue", create=True))
	impersonate = stack.enter_context(patch.object(event_processing.System, "Impersonate", return_value=impersonation, create=True))
	mount_network_share = stack.enter_context(patch.object(event_processing, "mount_network_share", side_effect=mount_side_effect))
	unmount_network_share = stack.enter_context(patch.object(event_processing, "unmount_network_share"))
	return impersonate, mount_network_share, unmount_network_share


def test_windows_smb_mount_retains_impersonation_until_unmount() -> None:
	thread = event_processing_thread()
	impersonation = MagicMock()

	with ExitStack() as stack:
		impersonate, mount_network_share, unmount_network_share = patch_windows_smb_mount(stack, impersonation)
		thread.mountDepotShare()

		impersonate.assert_called_once_with(username="DOMAIN\\pcpatch", password="password")
		impersonation.start.assert_called_once_with(logonType="NEW_CREDENTIALS")
		mount_network_share.assert_called_once()
		assert thread._depotShareMounted is True
		assert thread._depotShareImpersonation is impersonation
		impersonation.end.assert_not_called()

		thread.umountDepotShare()

		unmount_network_share.assert_called_once_with("P:")
		impersonation.end.assert_called_once_with()
		assert thread._depotShareMounted is False
		assert thread._depotShareImpersonation is None


def test_failed_windows_smb_mount_ends_impersonation() -> None:
	thread = event_processing_thread()
	impersonation = MagicMock()

	with ExitStack() as stack, pytest.raises(RuntimeError, match="mount failed"):
		patch_windows_smb_mount(stack, impersonation, mount_side_effect=RuntimeError("mount failed"))
		thread.mountDepotShare()

	impersonation.end.assert_called_once_with()
	assert thread._depotShareMounted is False
	assert thread._depotShareImpersonation is None


def test_failed_unmount_still_ends_impersonation() -> None:
	thread = event_processing_thread()
	impersonation = MagicMock()
	thread._depotShareMounted = True
	thread._depotShareImpersonation = impersonation

	with (
		patch.object(event_processing.config, "getDepotDrive", return_value="P:"),
		patch.object(event_processing, "unmount_network_share", side_effect=RuntimeError("unmount failed")),
	):
		thread.umountDepotShare()

	impersonation.end.assert_called_once_with()
	assert thread._depotShareMounted is False
	assert thread._depotShareImpersonation is None


@pytest.mark.parametrize("windows", [False, True])
def test_smart_login_run_actions_uses_local_cache_without_mount(tmp_path: Path, windows: bool) -> None:
	thread = event_processing_thread()
	thread.isLoginEvent = True
	thread.opsiclientd = MagicMock()
	thread.event = MagicMock()
	thread.event.eventConfig.useCachedProducts = False
	thread.event.eventConfig.updateActionProcessor = True
	thread.event.eventConfig.actionProcessorDesktop = "default"
	thread.event.eventConfig.actionProcessorProductIds = []
	thread.event.eventConfig.preActionProcessorCommand = ""
	thread.event.eventConfig.postActionProcessorCommand = ""
	thread.event.getActionProcessorCommand.return_value = "/bin/true"
	thread.getSessionId = MagicMock(return_value=1)
	thread.updateActionProcessor = MagicMock()
	thread.mountDepotShare = MagicMock()
	thread.umountDepotShare = MagicMock()
	service = MagicMock()
	service.session_cookie = None
	service.base_url = "https://config.test/rpc"

	with ExitStack() as stack:
		stack.enter_context(patch.object(event_processing, "RUNNING_ON_WINDOWS", windows))
		stack.enter_context(patch("opsiclientd.Config.RUNNING_ON_WINDOWS", windows))
		stack.enter_context(patch.object(EventProcessingThread, "service_client", new_callable=PropertyMock, return_value=service))
		stack.enter_context(patch.dict(event_processing.state._state, {"smart_cache_active": True}))
		stack.enter_context(patch.dict(event_processing.config._config["cache_service"], {"storage_dir": str(tmp_path)}))
		stack.enter_context(patch.dict(event_processing.config._config["depot_server"]))
		stack.enter_context(patch.object(event_processing.config, "_temporary_depot_path", None))
		stack.enter_context(patch.object(event_processing.config, "_temporaryDepotDrive", None))
		stack.enter_context(patch.object(event_processing, "set_registry_value"))
		stack.enter_context(patch.object(event_processing.timeline, "addEvent", return_value=1))
		stack.enter_context(patch.object(event_processing.timeline, "setEventEnd"))
		get_credentials = stack.enter_context(patch.object(event_processing.config, "getDepotserverCredentials"))

		thread.runActions([event_processing.ProductInfo("login", "1", "1", "")])

		thread.mountDepotShare.assert_not_called()
		get_credentials.assert_not_called()
		thread.updateActionProcessor.assert_called_once()
		thread.opsiclientd.runCommandInSession.assert_called_once()
		assert Path(event_processing.config.get_depot_path()) == tmp_path / "depot"
		assert event_processing.config.get("depot_server", "url").startswith("smb://localhost/")
		if windows:
			assert "smb://localhost/" in thread.opsiclientd.runCommandInSession.call_args.kwargs["command"]


def test_smart_login_action_processor_update_failure_stops_launch() -> None:
	thread = event_processing_thread()
	thread.isLoginEvent = True
	thread.opsiclientd = MagicMock()
	thread.event = MagicMock()
	thread.event.eventConfig.updateActionProcessor = True
	thread.event.getActionProcessorCommand.return_value = "/bin/true"
	thread.mountDepotShare = MagicMock()
	thread.updateActionProcessor = MagicMock(side_effect=RuntimeError("local update missing"))
	with (
		patch.object(event_processing.config, "get", return_value=True),
		patch.dict(event_processing.state._state, {"smart_cache_active": True}),
		patch.object(event_processing.config, "selectDepotserver"),
		patch.object(EventProcessingThread, "service_client", new_callable=PropertyMock, return_value=MagicMock()),
		patch.object(event_processing.timeline, "addEvent", return_value=1),
		patch.object(event_processing.timeline, "setEventEnd"),
		pytest.raises(RuntimeError, match="local update missing"),
	):
		thread.runActions([])
	thread.mountDepotShare.assert_not_called()
	thread.opsiclientd.runCommandInSession.assert_not_called()


def test_smart_login_updates_action_processor_from_cache(tmp_path: Path) -> None:
	thread = event_processing_thread()
	thread.isLoginEvent = True
	thread.opsiclientd = MagicMock()
	thread.opsiclientd.getCacheService.return_value.getProductCacheDir.return_value = str(tmp_path / "depot")
	thread.updateActionProcessorOld = MagicMock()
	thread.setActionProcessorInfo = MagicMock()
	service = MagicMock()
	service.productOnDepot_getIdents.return_value = []
	values = {
		("depot_server", "url"): "smb://localhost/noshare/cache/depot",
		("depot_server", "depot_id"): "depot.test",
		("action_processor", "remote_dir"): r"install\opsi-winst\files\opsi-winst",
		("action_processor", "remote_common_dir"): r"install\opsi-winst\files\common",
		("action_processor", "local_dir"): str(tmp_path / "local"),
		("action_processor", "filename"): "winst32.exe",
		("global", "host_id"): "client.opsi.test",
	}
	with (
		patch.object(event_processing.config, "get", side_effect=lambda section, option: values[section, option]),
		patch.dict(event_processing.state._state, {"smart_cache_active": True}),
		patch.object(EventProcessingThread, "service_client", new_callable=PropertyMock, return_value=service),
	):
		thread.updateActionProcessor()
	thread.updateActionProcessorOld.assert_called_once()
	assert Path(thread.updateActionProcessorOld.call_args.args[0]) == tmp_path / "depot" / "opsi-winst" / "files" / "opsi-winst"


@pytest.mark.parametrize("use_cached_products", [False, True])
def test_non_smart_login_keeps_existing_depot_flow(use_cached_products: bool) -> None:
	thread = event_processing_thread()
	thread.isLoginEvent = True
	thread.opsiclientd = MagicMock()
	thread.event = MagicMock()
	thread.event.eventConfig.useCachedProducts = use_cached_products
	thread.event.eventConfig.updateActionProcessor = True
	thread.event.eventConfig.actionProcessorDesktop = "default"
	thread.event.eventConfig.actionProcessorProductIds = []
	thread.event.eventConfig.preActionProcessorCommand = ""
	thread.event.eventConfig.postActionProcessorCommand = ""
	thread.event.getActionProcessorCommand.return_value = "/bin/true"
	thread.getSessionId = MagicMock(return_value=1)
	thread.updateActionProcessor = MagicMock()
	thread.mountDepotShare = MagicMock()
	service = MagicMock()
	service.session_cookie = None
	service.base_url = "https://config.test/rpc"
	with (
		patch.object(event_processing, "RUNNING_ON_WINDOWS", True),
		patch.dict(event_processing.state._state, {"smart_cache_active": False}),
		patch.object(event_processing.config, "selectDepotserver") as select_depot,
		patch.object(event_processing.config, "getDepotserverCredentials", return_value=("pcpatch", "secret")),
		patch.object(EventProcessingThread, "service_client", new_callable=PropertyMock, return_value=service),
		patch.object(event_processing, "set_registry_value"),
		patch.object(event_processing.timeline, "addEvent", return_value=1),
		patch.object(event_processing.timeline, "setEventEnd"),
	):
		thread.runActions([])
		assert "use_product_cache" not in select_depot.call_args.kwargs
		thread.mountDepotShare.assert_called_once()
		thread.opsiclientd.runCommandInSession.assert_called_once()
