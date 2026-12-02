# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
test_cache_backend

Tests for the SQLite backend, the modification tracker and the replicator.
"""

from __future__ import annotations

import json
from collections.abc import Generator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from opsi.opsi.service.model.object import (
	AuditHardware,
	AuditHardwareOnHost,
	AuditSoftware,
	AuditSoftwareOnClient,
	AuditSoftwareToLicensePool,
	ConfigState,
	HostGroup,
	LicenseContract,
	LicenseOnClient,
	LicensePool,
	LocalbootProduct,
	ObjectToGroup,
	OpsiClient,
	OpsiConfigserver,
	OpsiDepotserver,
	ProductDependency,
	ProductOnClient,
	ProductOnDepot,
	ProductPropertyState,
	SoftwareLicense,
	SoftwareLicenseToLicensePool,
	UnicodeConfig,
	UnicodeProductProperty,
)

from opsiclientd.nonfree.backend.base import ModificationTrackingBackend
from opsiclientd.nonfree.backend.replicator import BackendReplicator
from opsiclientd.nonfree.backend.sqlite import SQLiteBackend, SQLiteObjectBackendModificationTracker
from opsiclientd.nonfree.CacheBackend import ClientCacheBackend
from opsiclientd.sqlite import SQLite

SERVER_ID = "server.opsi.test"
DEPOT_ID = "depot.opsi.test"
CLIENT1_ID = "client1.opsi.test"
CLIENT2_ID = "client2.opsi.test"

HARDWARE_CONFIG = [
	{
		"Class": {"Type": "STRUCTURAL", "Opsi": "COMPUTER_SYSTEM"},
		"Values": [
			{"Type": "varchar(100)", "Scope": "g", "Opsi": "vendor"},
			{"Type": "varchar(100)", "Scope": "g", "Opsi": "model"},
			{"Type": "bigint", "Scope": "i", "Opsi": "totalPhysicalMemory"},
		],
	}
]

OBJECT_CLASSES = (
	"host",
	"product",
	"config",
	"group",
	"licenseContract",
	"licensePool",
	"softwareLicense",
	"auditHardware",
	"auditSoftware",
	"productDependency",
	"productProperty",
	"productOnDepot",
	"productOnClient",
	"productPropertyState",
	"configState",
	"objectToGroup",
	"auditHardwareOnHost",
	"auditSoftwareOnClient",
	"softwareLicenseToLicensePool",
	"licenseOnClient",
	"auditSoftwareToLicensePool",
)


@pytest.fixture(autouse=True)
def hardware_config() -> Generator[None]:
	AuditHardware.setHardwareConfig(HARDWARE_CONFIG)
	AuditHardwareOnHost.setHardwareConfig(HARDWARE_CONFIG)
	yield
	AuditHardware.setHardwareConfig([])
	AuditHardwareOnHost.setHardwareConfig([])


def create_backend(tmp_path: Path, name: str) -> SQLiteBackend:
	hardware_config_file = tmp_path / "hwaudit.json"
	hardware_config_file.write_text(json.dumps(HARDWARE_CONFIG), encoding="utf-8")
	backend = SQLiteBackend(
		database=str(tmp_path / f"{name}.sqlite"),
		depotId=DEPOT_ID,
		auditHardwareConfigFile=str(hardware_config_file),
		opsiPasswdFile=str(tmp_path / "passwd"),
	)
	backend.backend_createBase()
	return backend


def fill_backend(backend: SQLiteBackend) -> None:
	backend.host_insertObject(OpsiConfigserver(id=SERVER_ID, opsiHostKey="a" * 32))
	backend.host_insertObject(OpsiDepotserver(id=DEPOT_ID, opsiHostKey="b" * 32))
	backend.host_insertObject(OpsiClient(id=CLIENT1_ID, opsiHostKey="c" * 32, hardwareAddress="00:11:22:33:44:55"))
	backend.host_insertObject(OpsiClient(id=CLIENT2_ID, opsiHostKey="d" * 32))

	for product_id in ("my_prod", "other-prod"):
		backend.product_insertObject(
			LocalbootProduct(id=product_id, productVersion="1.0", packageVersion="2", name=product_id, changelog="x" * 70000)
		)
		backend.productOnDepot_insertObject(
			ProductOnDepot(productId=product_id, productType="LocalbootProduct", productVersion="1.0", packageVersion="2", depotId=DEPOT_ID)
		)
		backend.productOnClient_insertObject(
			ProductOnClient(
				productId=product_id,
				productType="LocalbootProduct",
				clientId=CLIENT1_ID,
				installationStatus="installed",
				productVersion="1.0",
				packageVersion="2",
				actionRequest="none",
			)
		)
	backend.productProperty_insertObject(
		UnicodeProductProperty(
			productId="my_prod",
			productVersion="1.0",
			packageVersion="2",
			propertyId="prop",
			possibleValues=["a", "b"],
			defaultValues=["a"],
		)
	)
	backend.productDependency_insertObject(
		ProductDependency(
			productId="my_prod",
			productVersion="1.0",
			packageVersion="2",
			productAction="setup",
			requiredProductId="other-prod",
			requiredAction="setup",
		)
	)
	backend.productPropertyState_insertObject(
		ProductPropertyState(productId="my_prod", propertyId="prop", objectId=CLIENT1_ID, values=["b"])
	)
	backend.config_insertObject(UnicodeConfig(id="my.config", possibleValues=["x", "y"], defaultValues=["x"]))
	backend.configState_insertObject(ConfigState(configId="my.config", objectId=CLIENT1_ID, values=["y"]))

	# The child is created first on purpose, replication has to sort the groups
	backend.group_insertObject(HostGroup(id="parent"))
	backend.group_insertObject(HostGroup(id="child", parentGroupId="parent"))
	backend.objectToGroup_insertObject(ObjectToGroup(groupType="HostGroup", groupId="child", objectId=CLIENT1_ID))

	backend.licenseContract_insertObject(LicenseContract(id="contract", description="a contract"))
	backend.licensePool_insertObject(LicensePool(id="pool", productIds=["my_prod"]))
	backend.softwareLicense_insertObject(SoftwareLicense(id="license", licenseContractId="contract", maxInstallations=2))
	backend.softwareLicenseToLicensePool_insertObject(
		SoftwareLicenseToLicensePool(softwareLicenseId="license", licensePoolId="pool", licenseKey="key")
	)
	backend.licenseOnClient_insertObject(LicenseOnClient(softwareLicenseId="license", licensePoolId="pool", clientId=CLIENT1_ID))

	# Values which need escaping
	software = AuditSoftware(name="it's :a \\ 50% *soft_ware*", version="1.0", subVersion="", language="", architecture="")
	backend.auditSoftware_insertObject(software)
	backend.auditSoftwareOnClient_insertObject(
		AuditSoftwareOnClient(
			name=software.name, version="1.0", subVersion="", language="", architecture="", clientId=CLIENT1_ID, usageFrequency=2
		)
	)
	backend.auditSoftwareToLicensePool_insertObject(
		AuditSoftwareToLicensePool(name=software.name, version="1.0", subVersion="", language="", architecture="", licensePoolId="pool")
	)
	backend.auditHardwareOnHost_insertObject(
		AuditHardwareOnHost(
			hardwareClass="COMPUTER_SYSTEM",
			hostId=CLIENT1_ID,
			vendor="Dell *Inc.*",
			model="xyz",
			totalPhysicalMemory=1024,
			firstseen="2024-01-01 00:00:00",
			lastseen="2024-01-02 00:00:00",
			state=1,
		)
	)


def get_all_hashes(backend: SQLiteBackend) -> dict[str, list[dict[str, Any]]]:
	return {
		object_class: sorted(
			(obj.toHash() for obj in getattr(backend, f"{object_class}_getObjects")()),
			key=lambda obj_hash: json.dumps(obj_hash, sort_keys=True, default=str),
		)
		for object_class in OBJECT_CLASSES
	}


def test_sqlite_session(tmp_path: Path) -> None:
	sql = SQLite(database=str(tmp_path / "test.sqlite"))
	with sql.session() as session:
		sql.execute(session, "CREATE TABLE `TEST` (`id` integer NOT NULL, `name` varchar(20), PRIMARY KEY (`id`))")
		with sql.session() as nested_session:
			assert nested_session is session
			assert sql.insert(nested_session, "TEST", {"name": "it's"}) == 1
		assert sql.update(session, "TEST", "`id` = 1", {"name": "changed", "id": None}) == 1

	with pytest.raises(RuntimeError), sql.session() as session:
		sql.insert(session, "TEST", {"name": "rolled back"})
		raise RuntimeError("fail")

	with sql.session() as session:
		assert sql.getTables(session) == {"TEST": ["id", "name"]}
		assert sql.getSet(session, "SELECT * FROM `TEST`") == [{"id": 1, "name": "changed"}]
		assert sql.getRows(session, "SELECT name FROM `TEST`") == [["changed"]]
		assert sql.getRow(session, "SELECT name FROM `TEST` WHERE id = 2") == []
		with pytest.raises(ValueError, match="Only queries"):
			sql.getSet(session, "DELETE FROM `TEST`")
		assert sql.delete(session, "TEST", "`id` = 1") == 1


def test_sqlite_recreates_defective_database(tmp_path: Path) -> None:
	database = tmp_path / "defective.sqlite"
	database.write_bytes(b"This is not a database" * 100)
	sql = SQLite(database=str(database))
	with sql.session() as session:
		assert sql.getTables(session) == {}


def test_filters(tmp_path: Path) -> None:
	backend = create_backend(tmp_path, "filters")
	fill_backend(backend)

	assert {p.id for p in backend.product_getObjects(id="my_*")} == {"my_prod"}
	assert {p.id for p in backend.product_getObjects(id="*prod")} == {"my_prod", "other-prod"}
	# Underscore and percent are no wildcards
	assert not backend.product_getObjects(id="my_pro_")
	assert not backend.product_getObjects(id="%")
	assert {p.id for p in backend.product_getObjects(id=["my_prod", "unknown"])} == {"my_prod"}
	assert len(backend.product_getObjects(id=[f"p{i}" for i in range(20)] + ["my_prod"])) == 1

	softwares = backend.auditSoftware_getObjects(name="it's :a \\ 50% *soft_ware*")
	assert len(softwares) == 1
	assert len(backend.auditSoftware_getObjects(name="it's :a*")) == 1
	assert len(backend.auditSoftware_getObjects(name="it's :a \\\\ 50%*")) == 0

	assert [h.id for h in backend.host_getObjects(type="OpsiDepotserver")] == [SERVER_ID, DEPOT_ID]
	assert [h.id for h in backend.host_getObjects(type="OpsiClient", attributes=["id"])] == [CLIENT1_ID, CLIENT2_ID]
	assert len(backend.host_getObjects(type="Host")) == 4


def test_object_lifecycle(tmp_path: Path) -> None:
	backend = create_backend(tmp_path, "lifecycle")
	fill_backend(backend)

	client = backend.host_getObjects(id=CLIENT1_ID)[0]
	client.setDescription("changed")
	backend.host_updateObject(client)
	assert backend.host_getObjects(id=CLIENT1_ID)[0].description == "changed"

	hardware = backend.auditHardwareOnHost_getObjects(hostId=CLIENT1_ID)
	assert len(hardware) == 1
	assert hardware[0].toHash()["vendor"] == "Dell *Inc.*"
	assert len(backend.auditHardware_getObjects(vendor="Dell *Inc.*")) == 1

	backend.host_deleteObjects([client])
	assert not backend.host_getObjects(id=CLIENT1_ID)
	assert not backend.productOnClient_getObjects(clientId=CLIENT1_ID)
	assert not backend.configState_getObjects(objectId=CLIENT1_ID)
	assert not backend.productPropertyState_getObjects(objectId=CLIENT1_ID)
	assert not backend.objectToGroup_getObjects()
	assert not backend.licenseOnClient_getObjects()
	assert not backend.auditHardwareOnHost_getObjects()
	assert backend.host_getObjects(id=CLIENT2_ID)

	backend.product_deleteObjects(backend.product_getObjects(id="my_prod"))
	assert not backend.productProperty_getObjects()
	assert not backend.productDependency_getObjects()
	assert [p.productId for p in backend.productOnDepot_getObjects()] == ["other-prod"]

	with pytest.raises(Exception, match="Product with id 'unknown'"):
		backend.productOnDepot_insertObject(
			ProductOnDepot(productId="unknown", productType="LocalbootProduct", productVersion="1", packageVersion="1", depotId=DEPOT_ID)
		)


def test_object_classes_match_schema(tmp_path: Path) -> None:
	# Attributes without a column are ignored when writing.
	# If this fails, an object class got a new attribute: add a column for it or remove the attribute before writing.
	backend = create_backend(tmp_path, "schema")
	fill_backend(backend)
	assert backend._sql.ignored_columns == set()


def test_attributes_without_column_are_ignored(tmp_path: Path) -> None:
	backend = create_backend(tmp_path, "resilient")
	fill_backend(backend)

	# Object class is newer than the database
	product_on_client = backend.productOnClient_getObjects(productId="my_prod")[0]
	vars(product_on_client)["newAttribute"] = "value"
	product_on_client.setActionRequest("setup")
	backend.productOnClient_insertObject(product_on_client)
	product_on_client.setActionRequest("update")
	backend.productOnClient_updateObject(product_on_client)
	assert backend.productOnClient_getObjects(productId="my_prod")[0].actionRequest == "update"
	assert backend._sql.ignored_columns == {("PRODUCT_ON_CLIENT", "newAttribute")}

	# Database was created by an older version
	with backend._sql.session() as session:
		backend._sql.execute(session, "ALTER TABLE `SOFTWARE` DROP COLUMN `isOperatingSystem`;")
	backend.auditSoftware_insertObject(
		AuditSoftware(name="os", version="1", subVersion="", language="", architecture="", isOperatingSystem=True)
	)
	assert backend.auditSoftware_getObjects(name="os")[0].isOperatingSystem is False

	# A column added later is used
	with backend._sql.session() as session:
		backend._sql.execute(session, "ALTER TABLE `PRODUCT_ON_CLIENT` ADD COLUMN `newAttribute` varchar(16);")
		backend.productOnClient_updateObject(product_on_client)
		assert backend._sql.getRow(session, "select `newAttribute` from `PRODUCT_ON_CLIENT` where `productId` = 'my_prod'") == ["value"]


def test_cache_attributes_of_product_on_client_are_not_stored(tmp_path: Path) -> None:
	read_backend = create_backend(tmp_path, "read")
	fill_backend(read_backend)
	cache_attributes = {"cacheRequest": "cache", "cacheStatus": "cached", "cacheVersion": "1.0-2", "cacheInfo": "info"}

	def with_cache_attributes() -> ProductOnClient:
		product_on_client = read_backend.productOnClient_getObjects(productId="my_prod")[0]
		vars(product_on_client).update(cache_attributes)
		return product_on_client

	def stored_cache_attributes(backend: SQLiteBackend) -> list[Any]:
		with backend._sql.session() as session:
			return backend._sql.getRow(
				session,
				"select `cacheRequest`, `cacheStatus`, `cacheVersion`, `cacheInfo` from `PRODUCT_ON_CLIENT` where `productId` = 'my_prod'",
			)

	write_backend = create_backend(tmp_path, "write")
	# Even a table with columns for the attributes does not store them
	with write_backend._sql.session() as session:
		for column in cache_attributes:
			write_backend._sql.execute(session, f"ALTER TABLE `PRODUCT_ON_CLIENT` ADD COLUMN `{column}` varchar(64);")

	product_on_client = with_cache_attributes()
	write_backend.host_insertObject(OpsiClient(id=CLIENT1_ID))
	write_backend.productOnClient_insertObject(product_on_client)
	assert stored_cache_attributes(write_backend) == [None, None, None, None]
	write_backend.productOnClient_updateObject(product_on_client)
	assert stored_cache_attributes(write_backend) == [None, None, None, None]

	# No warning for attributes that are ignored on purpose
	assert write_backend._sql.ignored_columns == set()
	product_on_client = write_backend.productOnClient_getObjects(productId="my_prod")[0]
	assert [getattr(product_on_client, attribute) for attribute in cache_attributes] == [None] * 4

	# Replication
	replicated_backend = create_backend(tmp_path, "replicated")
	BackendReplicator(read_backend, replicated_backend).replicate()
	assert replicated_backend.productOnClient_getObjects(productId="my_prod")


def test_sync_to_master_does_not_write_cache_attributes(tmp_path: Path) -> None:
	work_backend = create_backend(tmp_path, "work")
	snapshot_backend = create_backend(tmp_path, "snapshot")
	fill_backend(work_backend)
	fill_backend(snapshot_backend)
	product_on_client = work_backend.productOnClient_getObjects(productId="my_prod")[0]
	master_product_on_client = product_on_client.clone()
	vars(master_product_on_client).update({"cacheRequest": "cache", "cacheStatus": "cached", "cacheVersion": "1.0-2"})
	master_backend = MagicMock()
	master_backend.productOnClient_getObjects.return_value = [master_product_on_client]
	master_backend.productOnDepot_getObjects.return_value = []

	cache_backend = ClientCacheBackend(
		workBackend=work_backend,
		snapshotBackend=snapshot_backend,
		masterBackend=master_backend,
		clientId=CLIENT1_ID,
		depotId=DEPOT_ID,
		backendInfo={},
		auditHardwareConfigFile=str(tmp_path / "hwaudit.json"),
	)
	product_on_client.setActionProgress("installing")
	work_backend.productOnClient_updateObject(product_on_client)
	modifications = [{"command": "update", "objectClass": "ProductOnClient", "ident": product_on_client.getIdent()}]

	cache_backend._updateMasterFromWorkBackend(modifications)
	updated = master_backend.productOnClient_updateObjects.call_args.args[0]
	assert [(p.actionProgress, p.cacheRequest, p.cacheStatus, p.cacheVersion, p.cacheInfo) for p in updated] == [
		("installing", None, None, None, None)
	]

	# The attributes differ on the server, this does not prevent the deletion
	master_backend.reset_mock()
	master_backend.productOnClient_getObjects.return_value = [master_product_on_client]
	cache_backend._updateMasterFromWorkBackend([{**modifications[0], "command": "delete"}])
	assert len(master_backend.productOnClient_deleteObjects.call_args.args[0]) == 1


def test_credentials(tmp_path: Path) -> None:
	backend = create_backend(tmp_path, "credentials")
	backend.host_insertObject(OpsiDepotserver(id=DEPOT_ID, opsiHostKey="b" * 32))
	backend.host_insertObject(OpsiClient(id=CLIENT1_ID, opsiHostKey="c" * 32))

	backend.user_setCredentials(username="pcpatch", password="secret")
	backend.user_setCredentials(username="other", password="other-secret")
	backend.user_setCredentials(username="pcpatch", password="secret2")
	assert len((tmp_path / "passwd").read_text(encoding="utf-8").splitlines()) == 2
	assert backend.user_getCredentials("pcpatch")["password"] == "secret2"
	assert backend.user_getCredentials("other")["password"] == "other-secret"
	assert backend.user_getCredentials("pcpatch", hostId=CLIENT1_ID)["password"] != "secret2"
	with pytest.raises(Exception, match="not found"):
		backend.user_getCredentials("unknown")


@pytest.mark.parametrize("audit", [True, False], ids=["with audit", "without audit"])
def test_replicate_all(tmp_path: Path, audit: bool) -> None:
	read_backend = create_backend(tmp_path, "read")
	fill_backend(read_backend)
	write_backend = create_backend(tmp_path, "write")

	BackendReplicator(read_backend, write_backend).replicate(audit=audit)

	expected = get_all_hashes(read_backend)
	actual = get_all_hashes(write_backend)
	assert expected["host"]
	assert expected["objectToGroup"]
	for object_class in OBJECT_CLASSES:
		if not audit and object_class.startswith("audit") and "License" not in object_class:
			assert not actual[object_class], object_class
		else:
			assert actual[object_class] == expected[object_class], object_class
	assert {g.id for g in write_backend.group_getObjects()} == {"parent", "child"}
	assert write_backend.backend_getOptions()["additionalReferentialIntegrityChecks"] is True


def test_replicate_without_licenses(tmp_path: Path) -> None:
	read_backend = create_backend(tmp_path, "read")
	fill_backend(read_backend)
	write_backend = create_backend(tmp_path, "write")

	BackendReplicator(read_backend, write_backend).replicate(licenses=False)

	assert write_backend.product_getObjects()
	assert not write_backend.licensePool_getObjects()
	assert not write_backend.softwareLicense_getObjects()
	assert not write_backend.licenseOnClient_getObjects()
	assert not write_backend.auditSoftwareToLicensePool_getObjects()
	assert write_backend.auditSoftware_getObjects()


def test_replicate_filtered(tmp_path: Path) -> None:
	read_backend = create_backend(tmp_path, "read")
	fill_backend(read_backend)
	read_backend.productPropertyState_insertObject(
		ProductPropertyState(productId="my_prod", propertyId="prop", objectId=CLIENT2_ID, values=["a"])
	)
	read_backend.configState_insertObject(ConfigState(configId="my.config", objectId=CLIENT2_ID, values=["x"]))
	write_backend = create_backend(tmp_path, "write")
	# Content of the write backend is removed first
	write_backend.host_insertObject(OpsiClient(id="old.opsi.test"))

	BackendReplicator(read_backend, write_backend).replicate(
		serverIds=[],
		depotIds=[DEPOT_ID],
		clientIds=[CLIENT1_ID],
		groupIds=[],
		productIds=["my_prod"],
		productTypes=["LocalbootProduct"],
		audit=False,
		licenses=False,
	)

	assert sorted(h.id for h in write_backend.host_getObjects()) == sorted([SERVER_ID, DEPOT_ID, CLIENT1_ID])
	assert [p.id for p in write_backend.product_getObjects()] == ["my_prod"]
	assert [p.productId for p in write_backend.productOnDepot_getObjects()] == ["my_prod"]
	assert [p.productId for p in write_backend.productOnClient_getObjects()] == ["my_prod"]
	assert [p.productId for p in write_backend.productDependency_getObjects()] == ["my_prod"]
	assert [p.objectId for p in write_backend.productPropertyState_getObjects()] == [CLIENT1_ID]
	assert [c.objectId for c in write_backend.configState_getObjects()] == [CLIENT1_ID]
	assert {g.id for g in write_backend.group_getObjects()} == {"parent", "child"}
	assert [o.objectId for o in write_backend.objectToGroup_getObjects()] == [CLIENT1_ID]


def test_replicate_ignores_failing_objects(tmp_path: Path) -> None:
	read_backend = create_backend(tmp_path, "read")
	read_backend.host_insertObject(OpsiClient(id=CLIENT1_ID))
	read_backend.host_insertObject(OpsiClient(id=CLIENT2_ID))
	write_backend = create_backend(tmp_path, "write")

	original_insert = write_backend.host_insertObject

	def failing_insert(host: Any) -> None:
		if host.id == CLIENT1_ID:
			raise RuntimeError("failed")
		original_insert(host)

	write_backend.host_insertObject = failing_insert  # type: ignore[method-assign]
	BackendReplicator(read_backend, write_backend).replicate()
	assert [h.id for h in write_backend.host_getObjects()] == [CLIENT2_ID]


def test_sort_groups() -> None:
	groups = [
		HostGroup(id="grandchild", parentGroupId="child"),
		HostGroup(id="child", parentGroupId="parent"),
		HostGroup(id="parent"),
		HostGroup(id="orphan", parentGroupId="missing"),
	]
	assert [g.id for g in BackendReplicator._sortGroups(groups)] == ["parent", "child", "grandchild"]


def test_modification_tracker(tmp_path: Path) -> None:
	tracker = SQLiteObjectBackendModificationTracker(database=str(tmp_path / "tracker.sqlite"), lastModificationOnly=True)
	client = OpsiClient(id=CLIENT1_ID)
	tracker.objectInserted(None, client)
	tracker.objectUpdated(None, client)
	tracker.objectsDeleted(None, [OpsiClient(id=CLIENT2_ID)])
	software = AuditSoftware(name="it's", version="1", subVersion="", language="", architecture="")
	tracker.objectInserted(None, software)

	modifications = {(m["command"], m["objectClass"], m["ident"]) for m in tracker.getModifications()}
	assert modifications == {
		("update", "OpsiClient", CLIENT1_ID),
		("delete", "OpsiClient", CLIENT2_ID),
		("insert", "AuditSoftware", software.getIdent()),
	}
	assert tracker.getModifications(sinceDate="2999-01-01 00:00:00") == []

	tracker.clearModifications(objectClass="OpsiClient")
	assert [m["objectClass"] for m in tracker.getModifications()] == ["AuditSoftware"]
	tracker.clearModifications()
	assert tracker.getModifications() == []

	# Persisted in database
	tracker.objectInserted(None, client)
	tracker = SQLiteObjectBackendModificationTracker(database=str(tmp_path / "tracker.sqlite"))
	assert len(tracker.getModifications()) == 1


def test_client_cache_backend_tracks_modifications(tmp_path: Path) -> None:
	work_backend = create_backend(tmp_path, "work")
	snapshot_backend = create_backend(tmp_path, "snapshot")
	cache_backend = ClientCacheBackend(
		workBackend=work_backend,
		snapshotBackend=snapshot_backend,
		clientId=CLIENT1_ID,
		depotId=DEPOT_ID,
		backendInfo={},
		auditHardwareConfigFile=str(tmp_path / "hwaudit.json"),
	)
	assert isinstance(cache_backend, ModificationTrackingBackend)
	tracker = SQLiteObjectBackendModificationTracker(database=str(tmp_path / "tracker.sqlite"), lastModificationOnly=True)
	cache_backend.addBackendChangeListener(tracker)

	cache_backend.host_insertObject(OpsiClient(id=CLIENT1_ID, opsiHostKey="c" * 32))
	cache_backend.config_insertObject(UnicodeConfig(id="my.config", possibleValues=["x"], defaultValues=["x"]))
	cache_backend.configState_insertObject(ConfigState(configId="my.config", objectId=CLIENT1_ID, values=["x"]))
	cache_backend.configState_deleteObjects(cache_backend.configState_getObjects(objectId=CLIENT1_ID))

	assert [h.id for h in work_backend.host_getObjects()] == [CLIENT1_ID]
	assert [(m["command"], m["objectClass"]) for m in tracker.getModifications()] == [
		("insert", "OpsiClient"),
		("insert", "UnicodeConfig"),
		("delete", "ConfigState"),
	]

	cache_backend.removeBackendChangeListener(tracker)
	cache_backend.backend_setOptions({"additionalReferentialIntegrityChecks": False})
	assert work_backend.backend_getOptions()["additionalReferentialIntegrityChecks"] is False


def test_sync_to_master_ignores_attributes_missing_in_snapshot(tmp_path: Path) -> None:
	work_backend = create_backend(tmp_path, "work")
	snapshot_backend = create_backend(tmp_path, "snapshot")
	fill_backend(snapshot_backend)
	# Snapshot database was created by an older version
	with snapshot_backend._sql.session() as session:
		snapshot_backend._sql.execute(session, "ALTER TABLE `LICENSE_ON_CLIENT` DROP COLUMN `notes`;")

	license_on_client = snapshot_backend.licenseOnClient_getObjects()[0]
	master_license_on_client = license_on_client.clone()
	master_license_on_client.setNotes("not available in snapshot")
	master_backend = MagicMock()
	master_backend.licenseOnClient_getObjects.return_value = [master_license_on_client]

	cache_backend = ClientCacheBackend(
		workBackend=work_backend,
		snapshotBackend=snapshot_backend,
		masterBackend=master_backend,
		clientId=CLIENT1_ID,
		depotId=DEPOT_ID,
		backendInfo={},
		auditHardwareConfigFile=str(tmp_path / "hwaudit.json"),
	)
	cache_backend._updateMasterFromWorkBackend(
		[{"command": "delete", "objectClass": "LicenseOnClient", "ident": license_on_client.getIdent()}]
	)
	# The object is unchanged on the server as far as the snapshot can tell, deletion must not be prevented
	master_backend.licenseOnClient_deleteObjects.assert_called_once_with([license_on_client])
