# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
test_cache_service_rpc

Tests for the RPC interface of the config cache service.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from opsi.exception import BackendMissingDataError, OpsiLicenseConfigurationError, OpsiLicenseMissingError
from opsi.opsi.service.model.object import (
	AuditSoftwareOnClient,
	BoolProductProperty,
	ConfigState,
	LicenseOnClient,
	LocalbootProduct,
	OpsiClient,
	ProductDependency,
	ProductOnClient,
	ProductOnDepot,
	UnicodeConfig,
	UnicodeProductProperty,
)

from opsiclientd.nonfree.backend.rpc import OBJECT_TYPES, CacheServiceRPC
from opsiclientd.nonfree.backend.sqlite import SQLiteObjectBackendModificationTracker
from opsiclientd.nonfree.CacheBackend import ClientCacheBackend
from tests.test_cache_backend import (  # noqa: F401
	CLIENT1_ID,
	CLIENT2_ID,
	DEPOT_ID,
	HARDWARE_CONFIG,
	SERVER_ID,
	create_backend,
	fill_backend,
	hardware_config,
)


class RPCEnvironment:
	def __init__(self, tmp_path: Path) -> None:
		work_backend = create_backend(tmp_path, "work")
		fill_backend(work_backend)
		work_backend.config_insertObject(UnicodeConfig(id="clientconfig.depot.id", defaultValues=[DEPOT_ID], possibleValues=[DEPOT_ID]))
		work_backend.configState_insertObject(ConfigState(configId="clientconfig.depot.id", objectId=CLIENT1_ID, values=[DEPOT_ID]))
		self.work_backend = work_backend
		self.cache_backend = ClientCacheBackend(
			workBackend=work_backend,
			snapshotBackend=create_backend(tmp_path, "snapshot"),
			clientId=CLIENT1_ID,
			depotId=DEPOT_ID,
			backendInfo={"opsiVersion": "4.3.0.0"},
			auditHardwareConfigFile=str(tmp_path / "hwaudit.json"),
			opsiPasswdFile=str(tmp_path / "passwd"),
		)
		self.tracker = SQLiteObjectBackendModificationTracker(database=str(tmp_path / "tracker.sqlite"), lastModificationOnly=True)
		self.cache_backend.addBackendChangeListener(self.tracker)
		self.rpc: Any = CacheServiceRPC(self.cache_backend)

	def modifications(self) -> set[tuple[str, str, str]]:
		return {(m["command"], m["objectClass"], m["ident"]) for m in self.tracker.getModifications()}


@pytest.fixture
def env(tmp_path: Path) -> RPCEnvironment:
	return RPCEnvironment(tmp_path)


def test_interface(env: RPCEnvironment) -> None:
	interface = env.rpc.get_interface()
	assert not [name for name, method in interface.items() if method.deprecated]
	assert interface["host_createObjects"].params == ["hosts"]
	assert interface["host_getObjects"].params == ["*attributes", "**filter"]
	assert interface["host_getIdents"].params == ["*returnType", "**filter"]
	assert interface["productProperty_updateObject"].params == ["productProperty"]
	assert interface["productOnClient_delete"].params == ["productId", "clientId", "*productType"]
	assert "get_product_action_groups" not in interface
	assert "_backend" not in interface
	for object_type in OBJECT_TYPES:
		for suffix in ("insertObject", "updateObject", "createObjects", "updateObjects", "getObjects", "getIdents", "deleteObjects"):
			assert f"{object_type.prefix}_{suffix}" in interface
	assert interface["backend_getSystemConfiguration"].params == []
	assert env.rpc.backend_getSystemConfiguration()["log"]["size_limit"] > 0
	assert env.rpc.backend_getInterface() == [interface[name].as_dict() for name in sorted(interface)]


def test_generic_object_methods(env: RPCEnvironment) -> None:
	rpc = env.rpc
	assert sorted(rpc.host_getIdents(type="OpsiClient")) == [CLIENT1_ID, CLIENT2_ID]
	assert rpc.host_getIdents(type="OpsiClient", id=CLIENT1_ID, returnType="list") == [[CLIENT1_ID]]

	# Objects can be passed as dict
	rpc.host_createObjects([{"type": "OpsiClient", "id": "client3.opsi.test", "description": "new"}])
	assert rpc.host_getObjects(id="client3.opsi.test")[0].description == "new"

	# updateObjects updates existing objects without resetting other attributes and creates missing objects
	rpc.host_updateObjects([OpsiClient(id="client3.opsi.test", notes="notes"), OpsiClient(id="client4.opsi.test")])
	client3 = rpc.host_getObjects(id="client3.opsi.test")[0]
	assert (client3.description, client3.notes) == ("new", "notes")
	assert rpc.host_getIdents(id="client4.opsi.test") == ["client4.opsi.test"]

	# insertObject overwrites
	rpc.host_insertObject(OpsiClient(id="client3.opsi.test"))
	assert not rpc.host_getObjects(id="client3.opsi.test")[0].description

	rpc.host_delete(id="client3.opsi.test")
	rpc.host_deleteObjects(rpc.host_getObjects(id="client4.opsi.test"))
	assert not rpc.host_getObjects(id=["client3.opsi.test", "client4.opsi.test"])
	rpc.host_deleteObjects([])

	assert env.modifications() >= {
		("delete", "OpsiClient", "client3.opsi.test"),
		("delete", "OpsiClient", "client4.opsi.test"),
	}


def test_product_on_client(env: RPCEnvironment) -> None:
	rpc = env.rpc
	rpc.productOnClient_updateObjects(
		[
			ProductOnClient(
				productId="my_prod", productType="LocalbootProduct", clientId=CLIENT1_ID, actionRequest="setup", actionResult="failed"
			)
		]
	)
	poc = rpc.productOnClient_getObjects(clientId=CLIENT1_ID, productId="my_prod")[0]
	# Existing values are kept, installationStatus untouched
	assert (poc.actionRequest, poc.actionResult, poc.installationStatus) == ("setup", "failed", "installed")
	assert (poc.productVersion, poc.packageVersion) == ("1.0", "2")
	assert poc.modificationTime

	rpc.productOnClient_updateObjects(
		[ProductOnClient(productId="my_prod", productType="LocalbootProduct", clientId=CLIENT1_ID, installationStatus="not_installed")]
	)
	poc = rpc.productOnClient_getObjects(clientId=CLIENT1_ID, productId="my_prod")[0]
	assert (poc.installationStatus, poc.productVersion, poc.packageVersion, poc.actionRequest) == ("not_installed", None, None, "setup")

	# Versions are taken from the depot
	rpc.productOnClient_createObjects(
		[ProductOnClient(productId="my_prod", productType="LocalbootProduct", clientId=CLIENT1_ID, installationStatus="installed")]
	)
	poc = rpc.productOnClient_getObjects(clientId=CLIENT1_ID, productId="my_prod")[0]
	assert (poc.installationStatus, poc.productVersion, poc.packageVersion, poc.actionRequest) == ("installed", "1.0", "2", "none")

	assert ("insert", "ProductOnClient", f"my_prod;LocalbootProduct;{CLIENT1_ID}") in env.modifications()

	rpc.productOnClient_delete(productId="my_prod", clientId=CLIENT1_ID)
	assert [p.productId for p in rpc.productOnClient_getObjects(clientId=CLIENT1_ID)] == ["other-prod"]


def test_product_on_depot_insert_replaces_version(env: RPCEnvironment) -> None:
	rpc = env.rpc
	rpc.product_createObjects([LocalbootProduct(id="my_prod", productVersion="2.0", packageVersion="1")])
	rpc.productOnDepot_createObjects(
		[ProductOnDepot(productId="my_prod", productType="LocalbootProduct", productVersion="2.0", packageVersion="1", depotId=DEPOT_ID)]
	)
	assert [(p.productVersion, p.packageVersion) for p in rpc.productOnDepot_getObjects(productId="my_prod")] == [("2.0", "1")]


def test_set_product_state(env: RPCEnvironment) -> None:
	rpc = env.rpc
	rpc.setProductActionRequest("my_prod", CLIENT1_ID, "setup")
	poc = rpc.productOnClient_getObjects(clientId=CLIENT1_ID, productId="my_prod")[0]
	assert (poc.actionRequest, poc.actionResult, poc.actionProgress) == ("setup", "none", "")

	rpc.setProductActionProgress("my_prod", CLIENT1_ID, "installing 50%")
	assert rpc.productOnClient_getObjects(clientId=CLIENT1_ID, productId="my_prod")[0].actionProgress == "installing 50%"

	rpc.setProductInstallationStatus("my_prod", CLIENT1_ID, "installing")
	poc = rpc.productOnClient_getObjects(clientId=CLIENT1_ID, productId="my_prod")[0]
	assert (poc.installationStatus, poc.actionProgress, poc.actionResult) == ("unknown", "installing", "none")

	rpc.setProductInstallationStatus("my_prod", CLIENT1_ID, "installed")
	poc = rpc.productOnClient_getObjects(clientId=CLIENT1_ID, productId="my_prod")[0]
	assert (poc.installationStatus, poc.actionResult, poc.productVersion, poc.packageVersion) == ("installed", "successful", "1.0", "2")

	rpc.setProductInstallationStatus("my_prod", CLIENT1_ID, "failed")
	poc = rpc.productOnClient_getObjects(clientId=CLIENT1_ID, productId="my_prod")[0]
	assert (poc.installationStatus, poc.actionResult) == ("installed", "failed")

	with pytest.raises(BackendMissingDataError, match="not found on depot"):
		rpc.setProductActionRequest("unknown", CLIENT1_ID, "setup")


def set_setup_scripts(rpc: Any) -> None:
	for product_id in ("my_prod", "other-prod"):
		rpc.product_updateObjects(
			[LocalbootProduct(id=product_id, productVersion="1.0", packageVersion="2", setupScript="setup.opsiscript")]
		)
	rpc.productDependency_updateObjects(
		[
			ProductDependency(
				productId="my_prod",
				productVersion="1.0",
				packageVersion="2",
				productAction="setup",
				requiredProductId="other-prod",
				requiredAction="setup",
				requirementType="before",
			)
		]
	)


def test_set_product_action_request_with_dependencies(env: RPCEnvironment) -> None:
	rpc = env.rpc
	set_setup_scripts(rpc)
	rpc.productOnClient_delete(productId="other-prod", clientId=CLIENT1_ID)
	rpc.setProductActionRequestWithDependencies("my_prod", CLIENT1_ID, "setup")
	action_requests = {poc.productId: poc.actionRequest for poc in rpc.productOnClient_getObjects(clientId=CLIENT1_ID)}
	assert action_requests == {"my_prod": "setup", "other-prod": "setup"}

	sequence = rpc.productOnClient_getObjectsWithSequence(clientId=CLIENT1_ID, actionRequest="setup")
	assert [poc.productId for poc in sequence] == ["other-prod", "my_prod"]
	assert [poc.actionSequence for poc in sequence] == [0, 1]
	groups = rpc.productOnClient_getActionGroups(CLIENT1_ID)
	assert [poc["productId"] for g in groups for poc in g.product_on_clients] == ["other-prod", "my_prod"]


@pytest.mark.parametrize("with_base", [False, True])
@pytest.mark.parametrize("explorer_priority,manager_priority", [(-15, 10), (15, -10)])
def test_cached_rfc_uninstall_order(env: RPCEnvironment, with_base: bool, explorer_priority: int, manager_priority: int) -> None:
	rpc = env.rpc
	explorer = "ims-explorer--rfc182642"
	manager = "ibm-installation-manager--rfc182642"
	products = [(manager, manager_priority), (explorer, explorer_priority)]
	if with_base:
		products.extend([("ibm-installation-manager", manager_priority), ("ims-explorer", explorer_priority)])
	for product_id, priority in products:
		rpc.product_insertObject(
			LocalbootProduct(
				id=product_id, productVersion="1", packageVersion="1", priority=priority, uninstallScript="uninstall.opsiscript"
			)
		)
		rpc.productOnDepot_insertObject(
			ProductOnDepot(productId=product_id, productType="localboot", depotId=DEPOT_ID, productVersion="1", packageVersion="1")
		)
		rpc.productOnClient_insertObject(
			ProductOnClient(
				productId=product_id,
				productType="localboot",
				clientId=CLIENT1_ID,
				installationStatus="installed",
				actionRequest="uninstall" if product_id in (manager, explorer) else "none",
			)
		)
	rpc.productDependency_insertObject(
		ProductDependency(
			productId=explorer,
			productVersion="1",
			packageVersion="1",
			productAction="uninstall",
			requiredProductId="ibm-installation-manager",
			requiredInstallationStatus="installed",
			requirementType="before",
		)
	)
	sequence = rpc.productOnClient_getObjectsWithSequence(clientId=CLIENT1_ID, actionRequest="uninstall")
	assert [(poc.productId, poc.actionSequence) for poc in sequence] == [(explorer, 0), (manager, 1)]
	groups = rpc.productOnClient_getActionGroups(CLIENT1_ID)
	group = next(g for g in groups if explorer in g.priorities)
	assert group.priorities == {explorer: -explorer_priority, manager: -manager_priority}
	assert group.dependencies[explorer][0]["requiredProductId"] == "ibm-installation-manager"


def test_product_ordering(env: RPCEnvironment) -> None:
	rpc = env.rpc
	set_setup_scripts(rpc)
	ordering = rpc.getProductOrdering(DEPOT_ID)
	assert ordering["not_sorted"] == ["my_prod", "other-prod"]
	assert ordering["sorted"] == ["other-prod", "my_prod"]


def test_product_properties(env: RPCEnvironment) -> None:
	rpc = env.rpc
	rpc.productProperty_createObjects(
		[
			BoolProductProperty(productId="my_prod", productVersion="1.0", packageVersion="2", propertyId="flag", defaultValues=[False]),
			UnicodeProductProperty(
				productId="my_prod",
				productVersion="1.0",
				packageVersion="2",
				propertyId="multi",
				possibleValues=["a", "b", "c"],
				multiValue=True,
			),
		]
	)
	rpc.setProductProperties("my_prod", {"prop": "b", "flag": "true", "multi": ["a", "c"]})
	values = {pps.propertyId: pps.values for pps in rpc.productPropertyState_getObjects(productId="my_prod", objectId=CLIENT1_ID)}
	assert values == {"prop": ["b"], "flag": [True], "multi": ["a", "c"]}

	rpc.setProductProperty("my_prod", "prop", "a", CLIENT2_ID)
	assert rpc.productPropertyState_getObjects(productId="my_prod", objectId=CLIENT2_ID)[0].values == ["a"]

	with pytest.raises(ValueError, match="not multivalue"):
		rpc.setProductProperties("my_prod", {"prop": ["a", "b"]})
	with pytest.raises(BackendMissingDataError, match="not found for product"):
		rpc.setProductProperty("my_prod", "unknown", "a")


def test_clients_and_depots(env: RPCEnvironment) -> None:
	rpc = env.rpc
	assert rpc.getDepotId(CLIENT1_ID) == DEPOT_ID
	assert rpc.getDomain() == "opsi.test"
	assert rpc.configState_getClientToDepotserver(clientIds=[CLIENT1_ID]) == [
		{"depotId": DEPOT_ID, "clientId": CLIENT1_ID, "alternativeDepotIds": []}
	]
	assert rpc.configState_getClientToDepotserver(depotIds=["other.opsi.test"]) == []
	# Clients without config state use the default
	assert {c["clientId"] for c in rpc.configState_getClientToDepotserver()} == {CLIENT1_ID, CLIENT2_ID}
	assert rpc.accessControl_authenticated() is True


def test_get_product_hash(env: RPCEnvironment) -> None:
	rpc = env.rpc
	product_hash = rpc.getProduct_hash("my_prod", DEPOT_ID)
	assert product_hash["productId"] == "my_prod"
	assert product_hash["productType"] == "localboot"
	assert "id" not in product_hash and "type" not in product_hash
	assert product_hash["setupScript"] == ""
	assert rpc.getProduct_hash("other-prod")["productId"] == "other-prod"
	with pytest.raises(BackendMissingDataError):
		rpc.getProduct_hash("unknown")
	with pytest.raises(BackendMissingDataError):
		rpc.getProduct_hash("my_prod", "other.opsi.test")


def test_licenses(env: RPCEnvironment) -> None:
	rpc = env.rpc
	license_on_client = rpc.licenseOnClient_getOrCreateObject(CLIENT1_ID, licensePoolId="pool")
	assert license_on_client.softwareLicenseId == "license"
	assert rpc.licenseOnClient_getOrCreateObject(CLIENT1_ID, productId="my_prod").licensePoolId == "pool"
	assert rpc.licenseOnClient_getOrCreateObject(CLIENT1_ID, windowsSoftwareId=None, licensePoolId="pool").clientId == CLIENT1_ID

	with pytest.raises(OpsiLicenseMissingError):
		rpc.licenseOnClient_getOrCreateObject(CLIENT2_ID, licensePoolId="pool")
	with pytest.raises(OpsiLicenseConfigurationError):
		rpc.licenseOnClient_getOrCreateObject(CLIENT1_ID, licensePoolId="unknown")
	with pytest.raises(OpsiLicenseConfigurationError):
		rpc.licenseOnClient_getOrCreateObject(CLIENT1_ID, productId="other-prod")
	with pytest.raises(ValueError, match="You have to specify"):
		rpc.licenseOnClient_getOrCreateObject(CLIENT1_ID)

	rpc.deleteSoftwareLicenseUsage(CLIENT1_ID, licensePoolId="pool")
	assert not env.work_backend.licenseOnClient_getObjects()
	assert ("delete", "LicenseOnClient", f"license;pool;{CLIENT1_ID}") in env.modifications()
	rpc.licenseOnClient_insertObject(LicenseOnClient(softwareLicenseId="license", licensePoolId="pool", clientId=CLIENT1_ID))
	rpc.deleteSoftwareLicenseUsage(CLIENT1_ID, productId="my_prod")
	assert not env.work_backend.licenseOnClient_getObjects()


def test_audit_data(env: RPCEnvironment) -> None:
	rpc = env.rpc
	assert env.work_backend.auditSoftwareOnClient_getObjects()
	rpc.auditSoftwareOnClient_setObsolete(CLIENT1_ID)
	assert not env.work_backend.auditSoftwareOnClient_getObjects()
	rpc.auditSoftwareOnClient_updateObjects(
		[
			AuditSoftwareOnClient(
				name="soft", version="1", subVersion="", language="", architecture="", clientId=CLIENT1_ID, usageFrequency=1
			)
		]
	)
	rpc.auditSoftwareOnClient_updateObjects(
		[
			AuditSoftwareOnClient(
				name="soft", version="1", subVersion="", language="", architecture="", clientId=CLIENT1_ID, usageFrequency=5
			)
		]
	)
	assert [a.usageFrequency for a in env.work_backend.auditSoftwareOnClient_getObjects()] == [5]

	hardware = env.work_backend.auditHardwareOnHost_getObjects(hostId=CLIENT1_ID)
	assert len(hardware) == 1
	hardware[0].lastseen = "2000-01-01 00:00:00"
	hardware[0].state = 0
	rpc.auditHardwareOnHost_updateObjects(hardware)
	updated = env.work_backend.auditHardwareOnHost_getObjects(hostId=CLIENT1_ID)
	assert len(updated) == 1
	assert updated[0].state == 1
	assert updated[0].lastseen != "2000-01-01 00:00:00"

	rpc.auditHardwareOnHost_setObsolete(CLIENT1_ID)
	assert not env.work_backend.auditHardwareOnHost_getObjects()
	assert env.work_backend.auditHardware_getObjects()


def test_credentials_and_values(env: RPCEnvironment, tmp_path: Path) -> None:
	rpc = env.rpc
	rpc.user_setCredentials("pcpatch", "secret")
	assert rpc.user_getCredentials("pcpatch")["password"] == "secret"
	assert rpc.backend_info() == {"opsiVersion": "4.3.0.0"}
	assert "available_modules" in rpc.backend_getLicensingInfo()
	assert rpc.auditHardware_getConfig() == HARDWARE_CONFIG
	assert rpc.configState_getValues() == {}
	rpc.log_write("instlog", "data", CLIENT1_ID)
	rpc.backend_exit()
