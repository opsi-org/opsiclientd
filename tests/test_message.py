# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
test_message
"""

from __future__ import annotations

from typing import Any

from opsiclientd.Message import ChoiceSubject, MessageObserver, MessageSubject, ProgressSubject, ProgressSubjectProxy


class MessageCollector(MessageObserver):
	def __init__(self) -> None:
		self.messages: list[str] = []

	def messageChanged(self, subject: MessageSubject, message: str) -> None:
		self.messages.append(message)


def test_message_subject() -> None:
	subject = MessageSubject("message", title="Title", message="Hello", severity=2)
	assert (subject.getId(), subject.getTitle(), subject.getMessage(), subject.getSeverity()) == ("message", "Title", "Hello", 2)
	observer = MessageCollector()
	subject.attachObserver(observer)
	subject.setMessage("Changed")
	assert observer.messages == ["Changed"]
	assert subject.serializable() == {
		"id": "message",
		"type": "",
		"title": "Title",
		"class": "MessageSubject",
		"message": "Changed",
		"severity": 0,
	}
	subject.detachObserver(observer)
	subject.setMessage("Ignored")
	assert observer.messages == ["Changed"]


def test_choice_subject() -> None:
	called: list[Any] = []
	subject = ChoiceSubject("choice", multiValue=False, callbacks=[lambda s: called.append(("a", s)), lambda s: called.append(("b", s))])
	subject.setChoices(["a", "b"])
	assert subject.getSelectedIndexes() == [0]
	subject.setSelectedIndexes([1, 0, 5, -1])
	assert subject.getSelectedIndexes() == [0]
	subject.setSelectedIndexes(1)
	subject.selectChoice()
	assert called == [("b", subject)]
	assert subject.serializable()["choices"] == ["a", "b"]


def test_progress_subject() -> None:
	subject = ProgressSubject("progress", end=10, fireAlways=True)
	subject.addToState(5)
	assert (subject.getState(), subject.getPercent()) == (5, 50)
	subject.setState(100)
	assert (subject.getState(), subject.getPercent()) == (10, 100)
	subject.setState(-1)
	assert (subject.getState(), subject.getPercent()) == (0, 0)
	subject.setEndChangable(False)
	subject.setEnd(20)
	assert subject.getEnd() == 10


def test_progress_subject_proxy() -> None:
	source = ProgressSubject("source", end=4)
	proxy = ProgressSubjectProxy("proxy")
	source.attachObserver(proxy)
	source.setEnd(8)
	source.setMessage("Working", severity=1)
	source.setState(2)
	assert (proxy.getEnd(), proxy.getState(), proxy.getMessage(), proxy.getSeverity()) == (8, 2, "Working", 1)
