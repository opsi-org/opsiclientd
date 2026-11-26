# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from unittest.mock import MagicMock, PropertyMock, call, patch

import pytest
from opsi.system.session import DisplaySession, LinuxDisplaySessionClass, WindowsDisplaySessionState

import opsiclientd.EventProcessing as event_processing
from opsiclientd.EventProcessing import EventProcessingThread
from opsiclientd.Opsiclientd import Opsiclientd


@pytest.mark.parametrize("session_class", list(LinuxDisplaySessionClass) + [None])
@pytest.mark.parametrize("allow_greeter_session", [None, True, False])
def test_get_session_id(session_class: LinuxDisplaySessionClass | None, allow_greeter_session: bool | None) -> None:
	session = DisplaySession(id="wayland:/run/user/1000/wayland-0", is_current_console_session=True, linux_session_class=session_class)
	ocd = Opsiclientd.__new__(Opsiclientd)
	with (
		patch("opsiclientd.Opsiclientd.RUNNING_ON_WINDOWS", False),
		patch("opsiclientd.Opsiclientd.get_display_sessions", return_value=[session]),
	):
		if allow_greeter_session is None:
			result = ocd.getSessionId()
		else:
			result = ocd.getSessionId(allow_greeter_session=allow_greeter_session)
	excluded = allow_greeter_session is False and session_class in (
		LinuxDisplaySessionClass.GREETER,
		LinuxDisplaySessionClass.LOCK_SCREEN,
	)
	assert result == (None if excluded else session.id)


def test_get_session_id_windows() -> None:
	session = DisplaySession(id="1", user="alice", windows_state=WindowsDisplaySessionState.ACTIVE)
	ocd = Opsiclientd.__new__(Opsiclientd)
	with (
		patch("opsiclientd.Opsiclientd.RUNNING_ON_WINDOWS", True),
		patch("opsiclientd.Opsiclientd.get_display_sessions", return_value=[session]),
	):
		assert ocd.getSessionId(allow_greeter_session=False) == session.id
		assert ocd.getSessionId(username="alice", allow_greeter_session=False) == session.id


@pytest.mark.parametrize("is_login_event", [True, False])
@pytest.mark.parametrize("allow_greeter_session", [True, False])
def test_event_session_forwarding(is_login_event: bool, allow_greeter_session: bool) -> None:
	thread = EventProcessingThread.__new__(EventProcessingThread)
	thread.opsiclientd = MagicMock(spec=Opsiclientd)
	thread.event = MagicMock()
	thread.event.eventInfo = {"User": "alice"}
	thread.isLoginEvent = is_login_event

	assert thread.getSessionId(allow_greeter_session=allow_greeter_session) == thread.opsiclientd.getSessionId.return_value
	thread.opsiclientd.getSessionId.assert_called_once_with(
		username="alice" if is_login_event else None, allow_greeter_session=allow_greeter_session
	)


def test_only_action_processor_excludes_greeter() -> None:
	thread = EventProcessingThread.__new__(EventProcessingThread)
	thread.opsiclientd = MagicMock(spec=Opsiclientd)
	thread.opsiclientd.getSessionId.side_effect = ["greeter", None, "greeter"]
	thread.isLoginEvent = False
	thread.event = MagicMock()
	thread.event.getActionProcessorCommand.return_value = "/opt/opsi-script/opsi-script"
	thread.event.eventConfig.updateActionProcessor = False
	thread.event.eventConfig.preActionProcessorCommand = "pre-command"
	thread.event.eventConfig.postActionProcessorCommand = "post-command"
	thread.event.eventConfig.actionProcessorProductIds = []
	thread.event.eventConfig.actionProcessorTimeout = 123
	thread.setStatusMessage = MagicMock()
	thread.mountDepotShare = MagicMock()
	thread.umountDepotShare = MagicMock()
	service_client = MagicMock()
	service_client.session_cookie = None
	service_client.base_url = "https://localhost:4441"

	with (
		patch.object(event_processing, "RUNNING_ON_WINDOWS", False),
		patch.object(event_processing, "timeline"),
		patch.object(event_processing, "config") as config,
		patch.object(EventProcessingThread, "service_client", new_callable=PropertyMock, return_value=service_client),
	):
		config.getDepotserverCredentials.return_value = ("pcpatch", "test-password")
		config.get_depot_path.return_value = "/var/cache/opsi-client-agent/depot"
		config.replace.side_effect = lambda value: value
		thread.runActions([])

	assert thread.opsiclientd.getSessionId.call_args_list == [
		call(username=None, allow_greeter_session=True),
		call(username=None, allow_greeter_session=False),
		call(username=None, allow_greeter_session=True),
	]
	commands = thread.opsiclientd.runCommandInSession.call_args_list
	assert len(commands) == 3
	assert [(command.kwargs["command"].strip(), command.kwargs["session_id"]) for command in commands] == [
		("pre-command", "greeter"),
		("/opt/opsi-script/opsi-script", None),
		("post-command", "greeter"),
	]
