# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.

"""
Backend-Replicator.

The replicator allows replication from one backend into another.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from opsi.logging import get_logger
from opsi.opsi.service.model import object as model
from opsi.opsi.service.model.type import to_bool, to_list
from opsi_legacy.Util.Message import ProgressSubject

from opsiclientd.nonfree.backend.base import ConfigDataBackend

__all__ = ("BackendReplicator",)

logger = get_logger()

AUDIT_CLASSES = frozenset(("AuditHardware", "AuditSoftware", "AuditHardwareOnHost", "AuditSoftwareOnClient"))
LICENSE_CLASSES = frozenset(
	(
		"LicenseContract",
		"SoftwareLicense",
		"LicensePool",
		"SoftwareLicenseToLicensePool",
		"LicenseOnClient",
		"AuditSoftwareToLicensePool",
	)
)


class BackendReplicator:
	# The order is relevant because of the dependencies between the objects
	OBJECT_CLASSES = (
		"Host",
		"Product",
		"Config",
		"Group",
		"LicenseContract",
		"LicensePool",
		"SoftwareLicense",
		"AuditHardware",
		"AuditSoftware",
		"ProductDependency",
		"ProductProperty",
		"ProductOnDepot",
		"ProductOnClient",
		"ProductPropertyState",
		"ConfigState",
		"ObjectToGroup",
		"AuditHardwareOnHost",
		"AuditSoftwareOnClient",
		"SoftwareLicenseToLicensePool",
		"LicenseOnClient",
		"AuditSoftwareToLicensePool",
	)

	def __init__(self, readBackend: Any, writeBackend: ConfigDataBackend, cleanupFirst: bool = True) -> None:
		self.__readBackend = readBackend
		self.__writeBackend = writeBackend
		self.__cleanupFirst = to_bool(cleanupFirst)

		self.__overallProgressSubject = ProgressSubject(id="overall_replication", title="Replicating", end=100, fireAlways=True)
		self.__currentProgressSubject = ProgressSubject(id="current_replication", fireAlways=True)

	def getCurrentProgressSubject(self) -> ProgressSubject:
		return self.__currentProgressSubject

	def getOverallProgressSubject(self) -> ProgressSubject:
		return self.__overallProgressSubject

	@classmethod
	def _getObjectClassesToProcess(cls, audit: bool = True, licenses: bool = True) -> list[str]:
		return [
			objClass
			for objClass in cls.OBJECT_CLASSES
			if (audit or objClass not in AUDIT_CLASSES) and (licenses or objClass not in LICENSE_CLASSES)
		]

	@staticmethod
	def _sortGroups(groups: Sequence[model.Group]) -> list[model.Group]:
		"""
		Sort groups, so parent groups are always located before their children.
		"""
		sortedGroups: list[model.Group] = []
		addedGroupIds: set[str] = set()
		while groups:
			notAdded = []
			for group in groups:
				parentGroupId = group.getParentGroupId()
				if not parentGroupId or parentGroupId in addedGroupIds:
					logger.debug("Adding group '%s' with parent group '%s'", group, parentGroupId)
					sortedGroups.append(group)
					addedGroupIds.add(group.getId())
				else:
					logger.debug("Cannot add group '%s' parent group '%s' not added yet", group, parentGroupId)
					notAdded.append(group)
			if len(notAdded) == len(groups):
				for group in notAdded:
					logger.error("Failed to add group: %s", group)
				break
			groups = notAdded
		return sortedGroups

	def replicate(
		self,
		serverIds: list[str] | None = None,
		depotIds: list[str] | None = None,
		clientIds: list[str] | None = None,
		groupIds: list[str] | None = None,
		productIds: list[str] | None = None,
		productTypes: list[str] | None = None,
		audit: bool = True,
		licenses: bool = True,
	) -> None:
		"""
		Replicate (a part) of a opsi configuration database
		An empty list passed as a param means: replicate all known
		None as the only element of a list means: replicate none
		"""
		serverIds = to_list(serverIds or [])
		depotIds = to_list(depotIds or [])
		clientIds = to_list(clientIds or [])
		groupIds = to_list(groupIds or [])
		productIds = to_list(productIds or [])
		productTypes = to_list(productTypes or [])
		audit = to_bool(audit)
		licenses = to_bool(licenses)

		logger.info(
			"Replicating: serverIds=%s, depotIds=%s, clientIds=%s, groupIds=%s, productIds=%s, productTypes=%s, audit: %s, license: %s",
			serverIds,
			depotIds,
			clientIds,
			groupIds,
			productIds,
			productTypes,
			audit,
			licenses,
		)

		rb = self.__readBackend
		wb = self.__writeBackend
		aric = wb.backend_getOptions().get("additionalReferentialIntegrityChecks", True)
		wb.backend_setOptions({"additionalReferentialIntegrityChecks": False})

		try:
			if serverIds or depotIds or clientIds:
				if not serverIds:
					serverIds = [host.id for host in rb.host_getObjects(attributes=["id"], type="OpsiConfigserver")]
				if not depotIds:
					depotIds = [host.id for host in rb.host_getObjects(attributes=["id"], type="OpsiDepotserver")]
				if not clientIds:
					clientIds = [host.id for host in rb.host_getObjects(attributes=["id"], type="OpsiClient")]

			hostIds = [*serverIds, *depotIds, *clientIds]
			hostIds = list(dict.fromkeys(hostIds))

			objectClasses = self._getObjectClassesToProcess(audit, licenses)
			self.__overallProgressSubject.reset()
			end = len(objectClasses)
			if self.__cleanupFirst:
				end += 1
			self.__overallProgressSubject.setEnd(end)

			if self.__cleanupFirst:
				wb.backend_deleteBase()
				self.__overallProgressSubject.addToState(1)

			wb.backend_createBase()

			productOnDepots = []
			if depotIds:
				productOnDepots = rb.productOnDepot_getObjects(depotId=depotIds, productId=productIds, productType=productTypes)
				productIdsOnDepot = {productOnDepot.productId for productOnDepot in productOnDepots}

				if productIdsOnDepot:
					if not productIds:
						productIds = list(productIdsOnDepot)
					else:
						productIds = [productId for productId in productIds if productId in productIdsOnDepot]

			for objClass in objectClasses:
				subClasses: list[str | None] = [None]
				if objClass == "Host":
					subClasses = ["OpsiConfigserver", "OpsiDepotserver", "OpsiClient"]

				self.__overallProgressSubject.setMessage(f"Replicating {objClass}")
				self.__currentProgressSubject.setTitle(f"Replicating {objClass}")
				for subClass in subClasses:
					filter: dict[str, Any] = {}
					if subClass == "OpsiConfigserver":
						filter = {"type": subClass, "id": serverIds}
					elif subClass == "OpsiDepotserver":
						filter = {"type": subClass, "id": depotIds}
					elif subClass == "OpsiClient":
						filter = {"type": subClass, "id": clientIds}
					elif objClass == "Group":
						filter = {"id": groupIds}
					elif objClass == "Product":
						filter = {"id": productIds}
					elif objClass == "ProductOnClient":
						filter = {
							"productType": productTypes,
							"productId": productIds,
							"clientId": clientIds,
						}
					elif objClass == "ProductOnDepot":
						filter = {
							"productType": productTypes,
							"productId": productIds,
							"depotId": depotIds,
						}
					elif objClass in ("ProductDependency", "ProductProperty"):
						filter = {"productId": productIds}
					elif objClass == "ProductPropertyState":
						filter = {
							"productId": productIds,
							"objectId": hostIds,
						}
					elif objClass == "ConfigState":
						filter = {"objectId": hostIds}
					elif objClass == "ObjectToGroup":
						objectIds = productIds + hostIds if productIds and hostIds else []
						filter = {"objectId": objectIds}
					elif objClass == "LicenseOnClient":
						filter = {"clientId": clientIds}

					logger.notice("Replicating class '%s', filter: %s", objClass, filter)
					Class = getattr(model, subClass or objClass)
					prefix = Class.backendMethodPrefix

					self.__currentProgressSubject.reset()
					self.__currentProgressSubject.setMessage("Reading objects")
					self.__currentProgressSubject.setEnd(1)

					if objClass == "ProductOnDepot" and productOnDepots:
						objs = productOnDepots
					else:
						objs = getattr(rb, f"{prefix}_getObjects")(**filter)

					self.__currentProgressSubject.addToState(1)
					if objClass == "Group":
						objs = self._sortGroups(objs)

					self.__currentProgressSubject.reset()
					self.__currentProgressSubject.setMessage("Writing objects")
					self.__currentProgressSubject.setEnd(len(objs))
					insertObject = getattr(wb, f"{prefix}_insertObject")
					for obj in objs:
						try:
							insertObject(obj)
						except Exception as err:
							logger.debug(err, exc_info=True)
							logger.error("Failed to replicate object %s: %s", obj, err)
						self.__currentProgressSubject.addToState(1)
					self.__currentProgressSubject.setState(len(objs))

				self.__overallProgressSubject.addToState(1)
		finally:
			wb.backend_setOptions({"additionalReferentialIntegrityChecks": aric})
