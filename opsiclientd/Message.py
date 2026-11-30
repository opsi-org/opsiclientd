# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Message

Working with subjects and progress information.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Sequence
from typing import Any

from opsi.logging import get_logger
from opsi.opsi.service.model.type import to_bool, to_int, to_int_list, to_list, to_string, to_string_list

__all__ = (
	"ChoiceObserver",
	"ChoiceSubject",
	"MessageObserver",
	"MessageSubject",
	"MessageSubjectProxy",
	"ProgressObserver",
	"ProgressSubject",
	"ProgressSubjectProxy",
	"Subject",
	"SubjectsObserver",
)

logger = get_logger()


class MessageObserver:
	def messageChanged(self, subject: MessageSubject, message: str) -> None:
		pass


class ChoiceObserver(MessageObserver):
	def selectedIndexesChanged(self, subject: MessageSubject, selectedIndexes: list[int]) -> None:
		pass

	def choicesChanged(self, subject: MessageSubject, choices: list[str]) -> None:
		pass


class ProgressObserver(MessageObserver):
	def progressChanged(self, subject: MessageSubject, state: int, percent: float, timeSpend: int, timeLeft: int, speed: int) -> None:
		pass

	def endChanged(self, subject: MessageSubject, end: int) -> None:
		pass


class Subject:
	def __init__(self, id: str, type: str = "", title: str = "", **args: Any) -> None:
		self._id = to_string(id)
		self._type = to_string(type)
		self._title = to_string(title)
		self._observers: list[Any] = []

	def reset(self) -> None:
		pass

	def getClass(self) -> str:
		return self.__class__.__name__

	def getId(self) -> str:
		return self._id

	def getType(self) -> str:
		return self._type

	def getTitle(self) -> str:
		return self._title

	def setTitle(self, title: str) -> None:
		self._title = to_string(title)

	def attachObserver(self, observer: Any) -> None:
		if observer not in self._observers:
			self._observers.append(observer)

	def detachObserver(self, observer: Any) -> None:
		if observer in self._observers:
			self._observers.remove(observer)

	def serializable(self) -> dict[str, Any]:
		return {
			"id": self.getId(),
			"type": self.getType(),
			"title": self.getTitle(),
			"class": self.getClass(),
		}

	def __str__(self) -> str:
		return f"<{self.__class__.__name__} type: {self._type}, id: {self._id}>"

	def __repr__(self) -> str:
		return self.__str__()


class MessageSubject(Subject):
	def __init__(self, id: str, type: str = "", title: str = "", **args: Any) -> None:
		Subject.__init__(self, id, type, title, **args)
		self.reset()
		if "message" in args:
			self._message = to_string(args["message"])
		if "severity" in args:
			self._severity = to_int(args["severity"])
		logger.debug("MessageSubject '%s' created", self._id)

	def reset(self) -> None:
		Subject.reset(self)
		self._message = ""
		self._severity = 0

	def setMessage(self, message: str, severity: int = 0) -> None:
		self._message = to_string(message)
		self._severity = to_int(severity)
		self._notifyMessageChanged()

	def getMessage(self) -> str:
		return self._message

	def getSeverity(self) -> int:
		return self._severity

	def _notifyMessageChanged(self) -> None:
		for observer in self._observers:
			observer.messageChanged(self, self._message)

	def serializable(self) -> dict[str, Any]:
		subject = Subject.serializable(self)
		subject["message"] = self.getMessage()
		subject["severity"] = self.getSeverity()
		return subject


class ChoiceSubject(MessageSubject):
	def __init__(self, id: str, type: str = "", title: str = "", **args: Any) -> None:
		MessageSubject.__init__(self, id, type, title, **args)
		self.reset()
		self._callbacks: list[Callable[..., Any]] = []
		if "multiValue" in args:
			self._multiValue = to_bool(args["multiValue"])
		if "choices" in args:
			self._choices = to_string_list(args["choices"])
		if "selectedIndexes" in args:
			self._selectedIndexes = to_int_list(args["selectedIndexes"])
		if "callbacks" in args:
			self._callbacks = args["callbacks"]
		logger.debug("ChoiceSubject '%s' created", self._id)

	def reset(self) -> None:
		MessageSubject.reset(self)
		self._choices: list[str] = []
		self._selectedIndexes: list[int] = []
		self._multiValue = True

	def getMultiValue(self) -> bool:
		return self._multiValue

	def setSelectedIndexes(self, selectedIndexes: list[int] | int) -> None:
		self._selectedIndexes = []
		for selectedIndex in to_int_list(selectedIndexes):
			if (selectedIndex < 0) or (selectedIndex > len(self._choices) - 1) or selectedIndex in self._selectedIndexes:
				continue
			if self._multiValue:
				self._selectedIndexes.append(selectedIndex)
			else:
				self._selectedIndexes = [selectedIndex]
		self._notifySelectedIndexesChanged()

	def getSelectedIndexes(self) -> list[int]:
		return self._selectedIndexes

	def setChoices(self, choices: list[str] | str) -> None:
		self._choices = to_string_list(choices)
		if self._choices and not self._selectedIndexes:
			self._selectedIndexes = [0]
		self._notifyChoicesChanged()

	def getChoices(self) -> list[str]:
		return self._choices

	def selectChoice(self) -> None:
		logger.debug("ChoiceSubject.selectChoice()")
		for selectedIndex in self._selectedIndexes:
			if 0 <= selectedIndex < len(self._callbacks):
				logger.notice("Executing callback %s", self._callbacks[selectedIndex])
				self._callbacks[selectedIndex](self)

	def setCallbacks(self, callbacks: Sequence[Callable[..., Any]] | Callable[..., Any]) -> None:
		self._callbacks = to_list(callbacks)

	def _notifySelectedIndexesChanged(self) -> None:
		for observer in self._observers:
			observer.selectedIndexesChanged(self, self._selectedIndexes)

	def _notifyChoicesChanged(self) -> None:
		for observer in self._observers:
			observer.choicesChanged(self, self._choices)

	def serializable(self) -> dict[str, Any]:
		subject = MessageSubject.serializable(self)
		subject["choices"] = self.getChoices()
		subject["selectedIndexes"] = self.getSelectedIndexes()
		return subject


class ProgressSubject(MessageSubject):
	def __init__(self, id: str, type: str = "", title: str = "", **args: Any) -> None:
		MessageSubject.__init__(self, id, type, title, **args)
		self.reset()
		self._fireAlways = True
		self._endChangable = True
		if "end" in args:
			self._end = max(to_int(args["end"]), 0)
		for key in ("percent", "state", "timeStarted", "timeSpend", "timeLeft", "timeFired", "speed"):
			if key in args:
				setattr(self, f"_{key}", args[key])
		if "fireAlways" in args:
			self._fireAlways = to_bool(args["fireAlways"])
		logger.debug("ProgressSubject '%s' created", self._id)

	def reset(self) -> None:
		MessageSubject.reset(self)
		self._end = 0
		self._endChangable = True
		self._percent: float = 0
		self._state = 0
		self._timeStarted = time.time()
		self._timeSpend = 0
		self._timeLeft = 0
		self._timeFired = 0
		self._speed = 0
		self._notifyEndChanged()
		self._notifyProgressChanged()

	def setEndChangable(self, changable: bool) -> None:
		self._endChangable = to_bool(changable)

	def setEnd(self, end: int) -> None:
		if not self._endChangable:
			return

		self._end = max(to_int(end), 0)
		self.setState(self._state)
		self._notifyEndChanged()

	def setState(self, state: int) -> None:
		state = to_int(state)
		if state <= 0:
			state = 0
			self._percent = 0
		if state > self._end:
			state = self._end
			self._percent = 100
		self._state = state

		now = int(time.time())
		if self._fireAlways or (self._timeFired != now) or (self._state in (0, self._end)):
			if self._state == 0:
				self._percent = 0
			elif self._end == 0:
				self._percent = 100
			else:
				self._percent = 100 * (self._state / self._end)

			self._timeSpend = int(now - self._timeStarted)
			if self._timeSpend:
				self._speed = max(int(self._state / self._timeSpend), 0)
				if self._speed > 0:
					self._timeLeft = int(((self._timeLeft * 2.0) + (self._end - self._state) / self._speed) / 3.0)

			self._timeFired = now
			self._notifyProgressChanged()

	def addToState(self, amount: int) -> None:
		self.setState(self._state + to_int(amount))

	def getEnd(self) -> int:
		return self._end

	def getState(self) -> int:
		return self._state

	def getPercent(self) -> float:
		return self._percent

	def getTimeSpend(self) -> int:
		return self._timeSpend

	def getTimeLeft(self) -> int:
		return self._timeLeft

	def getSpeed(self) -> int:
		return self._speed

	def _notifyProgressChanged(self) -> None:
		for observer in self._observers:
			observer.progressChanged(self, self._state, self._percent, self._timeSpend, self._timeLeft, self._speed)

	def _notifyEndChanged(self) -> None:
		for observer in self._observers:
			observer.endChanged(self, self._end)

	def serializable(self) -> dict[str, Any]:
		subject = MessageSubject.serializable(self)
		subject["end"] = self.getEnd()
		subject["state"] = self.getState()
		subject["percent"] = self.getPercent()
		subject["timeSpend"] = self.getTimeSpend()
		subject["timeLeft"] = self.getTimeLeft()
		subject["speed"] = self.getSpeed()
		return subject


class SubjectsObserver(ChoiceObserver, ProgressObserver):
	def __init__(self) -> None:
		self._subjects: list[MessageSubject] = []

	def setSubjects(self, subjects: list[MessageSubject]) -> None:
		for subject in self._subjects:
			subject.detachObserver(self)
		self._subjects = subjects
		for subject in self._subjects:
			subject.attachObserver(self)
		self.subjectsChanged(self._subjects)

	def addSubject(self, subject: MessageSubject) -> None:
		if subject not in self._subjects:
			self._subjects.append(subject)
			subject.attachObserver(self)
		self.subjectsChanged(self._subjects)

	def removeSubject(self, subject: MessageSubject) -> None:
		if subject in self._subjects:
			subject.detachObserver(self)
			self._subjects.remove(subject)
		self.subjectsChanged(self._subjects)

	def getSubjects(self) -> list[MessageSubject]:
		return self._subjects

	def subjectsChanged(self, subjects: list[MessageSubject]) -> None:
		pass


class MessageSubjectProxy(ProgressSubject, ProgressObserver, ChoiceSubject, ChoiceObserver):
	"""
	A subject which mirrors the state of the subject it is attached to.
	"""

	def __init__(self, id: str, type: str = "", title: str = "", **args: Any) -> None:
		ChoiceSubject.__init__(self, id, type, title, **args)
		ProgressSubject.__init__(self, id, type, title, **args)

	def messageChanged(self, subject: MessageSubject, message: str) -> None:
		self.setMessage(message, severity=subject.getSeverity())

	def selectedIndexesChanged(self, subject: MessageSubject, selectedIndexes: list[int]) -> None:
		self.setSelectedIndexes(selectedIndexes)

	def choicesChanged(self, subject: MessageSubject, choices: list[str]) -> None:
		self.setChoices(choices)

	def progressChanged(self, subject: MessageSubject, state: int, percent: float, timeSpend: int, timeLeft: int, speed: int) -> None:
		self.setState(state)

	def endChanged(self, subject: MessageSubject, end: int) -> None:
		self.setEnd(end)


class ProgressSubjectProxy(MessageSubjectProxy):
	pass
