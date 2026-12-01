# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.

"""
RPC interface of the config cache service.

Imitates the (non-deprecated) RPC interface of opsiconfd on top of the ClientCacheBackend.
"""

from __future__ import annotations

import inspect
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from opsi.exception import (
	BackendBadValueError,
	BackendConfigurationError,
	BackendError,
	BackendMissingDataError,
	OpsiLicenseConfigurationError,
	OpsiLicenseMissingError,
)
from opsi.logging import get_logger
from opsi.opsi.service.model import object as model
from opsi.opsi.service.model.object import BaseObject, LocalbootProduct, Product, ProductOnClient, ProductPropertyState
from opsi.opsi.service.model.type import (
	to_bool,
	to_host_id,
	to_license_pool_id,
	to_list,
	to_object_class,
	to_object_class_list,
	to_product_id,
	to_product_property_id,
	to_string,
	to_string_list,
)

from opsiclientd.nonfree.backend.base import ConfigDataBackend
from opsiclientd.nonfree.RPCProductDependencyMixin import RPCProductDependencyMixin
from opsiclientd.webserver.rpc.interface import Interface

if TYPE_CHECKING:
	from opsiclientd.nonfree.CacheBackend import ClientCacheBackend

__all__ = ("CacheServiceRPC",)

logger = get_logger()


def timestamp() -> str:
	return datetime.now(UTC).strftime("%Y-%m-%d %H:%M:%S")


@dataclass(frozen=True)
class ObjectType:
	cls: type[BaseObject]
	# Parameters of the <prefix>_delete method, parameters with a default value are written as "name=default"
	delete_params: tuple[str, ...] = ()

	@property
	def prefix(self) -> str:
		return self.cls.backendMethodPrefix

	@property
	def singular(self) -> str:
		return _first_parameter(getattr(ConfigDataBackend, f"{self.prefix}_insertObject"))

	@property
	def plural(self) -> str:
		return _first_parameter(getattr(ConfigDataBackend, f"{self.prefix}_deleteObjects"))


def _first_parameter(function: Any) -> str:
	return list(inspect.signature(function).parameters)[1]


OBJECT_TYPES = (
	ObjectType(model.Host, ("id",)),
	ObjectType(model.Config, ("id",)),
	ObjectType(model.ConfigState, ("configId", "objectId")),
	ObjectType(model.Product, ("id",)),
	ObjectType(model.ProductProperty, ("productId", "productVersion", "packageVersion", "propertyId")),
	ObjectType(model.ProductDependency, ("productId", "productVersion", "packageVersion", "productAction", "requiredProductId")),
	ObjectType(model.ProductOnDepot, ("productId", "depotId", "productType=None", "productVersion=None", "packageVersion=None")),
	ObjectType(model.ProductOnClient, ("productId", "clientId", "productType=None")),
	ObjectType(model.ProductPropertyState, ("productId", "propertyId", "objectId")),
	ObjectType(model.Group, ("id",)),
	ObjectType(model.ObjectToGroup, ("groupType", "groupId", "objectId")),
	ObjectType(model.LicenseContract, ("id",)),
	ObjectType(model.SoftwareLicense, ("id",)),
	ObjectType(model.LicensePool, ("id",)),
	ObjectType(model.SoftwareLicenseToLicensePool, ("softwareLicenseId", "licensePoolId")),
	ObjectType(model.LicenseOnClient, ("softwareLicenseId", "licensePoolId", "clientId")),
	ObjectType(model.AuditSoftware, ("name", "version", "subVersion", "language", "architecture")),
	ObjectType(model.AuditSoftwareToLicensePool, ("name", "version", "subVersion", "language", "architecture", "licensePoolId")),
	ObjectType(model.AuditSoftwareOnClient, ("name", "version", "subVersion", "language", "architecture", "clientId")),
	ObjectType(model.AuditHardware),
	ObjectType(model.AuditHardwareOnHost),
)
OBJECT_TYPE_BY_PREFIX = {object_type.prefix: object_type for object_type in OBJECT_TYPES}

# The signature of the generated methods is relevant, because it is exposed in the interface and used to map the rpc parameters.
OBJECT_METHODS_TEMPLATE = """
def {prefix}_insertObject(self, {singular}):
	return self._write_object(_object_type, {singular}, update=False)

def {prefix}_updateObject(self, {singular}):
	return self._write_object(_object_type, {singular}, update=True)

def {prefix}_createObjects(self, {plural}):
	for obj in to_object_class_list({plural}, _object_type.cls):
		self._write_object(_object_type, obj, update=False)

def {prefix}_updateObjects(self, {plural}):
	for obj in to_object_class_list({plural}, _object_type.cls):
		self._write_object(_object_type, obj, update=self._object_exists(_object_type, obj))

def {prefix}_getObjects(self, attributes=None, **filter):
	return self._backend.{prefix}_getObjects(attributes, **filter)

def {prefix}_getIdents(self, returnType="str", **filter):
	return [obj.getIdent(returnType) for obj in self._backend.{prefix}_getObjects(**filter)]

def {prefix}_deleteObjects(self, {plural}):
	objs = to_object_class_list({plural}, _object_type.cls)
	if objs:
		self._backend.{prefix}_deleteObjects(objs)
"""

OBJECT_DELETE_TEMPLATE = """
def {prefix}_delete(self, {params}):
	self._delete_objects(_object_type, {filter})
"""


def _create_object_methods(object_type: ObjectType) -> dict[str, Any]:
	source = OBJECT_METHODS_TEMPLATE.format(prefix=object_type.prefix, singular=object_type.singular, plural=object_type.plural)
	if object_type.delete_params:
		names = [param.split("=", 1)[0] for param in object_type.delete_params]
		source += OBJECT_DELETE_TEMPLATE.format(
			prefix=object_type.prefix,
			params=", ".join(object_type.delete_params),
			filter=", ".join(f"{name}={name}" for name in names),
		)
	namespace: dict[str, Any] = {"_object_type": object_type, "to_object_class_list": to_object_class_list}
	exec(source, namespace)
	return {name: function for name, function in namespace.items() if name.startswith(f"{object_type.prefix}_")}


class CacheServiceRPC(RPCProductDependencyMixin, Interface):
	"""
	The methods <object>_insertObject, _updateObject, _createObjects, _updateObjects, _getObjects, _getIdents,
	_deleteObjects and _delete are generated for all object types (see OBJECT_TYPES).
	All changes are executed on the cache backend, so they are tracked and synced to the service later.
	"""

	if TYPE_CHECKING:
		# Generated methods used internally
		def host_getIdents(self, returnType: str = "str", **filter: Any) -> list[str]: ...
		def product_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[Product]: ...
		def productOnClient_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[ProductOnClient]: ...
		def productOnClient_updateObjects(self, productOnClients: list[ProductOnClient] | ProductOnClient) -> None: ...
		def productOnDepot_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[model.ProductOnDepot]: ...
		def productProperty_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[model.ProductProperty]: ...
		def productPropertyState_createObjects(self, productPropertyStates: list[ProductPropertyState]) -> None: ...
		def productPropertyState_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[ProductPropertyState]: ...
		def licensePool_getIdents(self, returnType: str = "str", **filter: Any) -> list[str]: ...
		def licenseOnClient_delete(self, softwareLicenseId: str | None, licensePoolId: str, clientId: str) -> None: ...
		def auditSoftwareOnClient_deleteObjects(self, auditSoftwareOnClients: list[model.AuditSoftwareOnClient]) -> None: ...
		def auditHardwareOnHost_deleteObjects(self, auditHardwareOnHosts: list[model.AuditHardwareOnHost]) -> None: ...
		def auditSoftware_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[model.AuditSoftware]: ...
		def auditSoftwareToLicensePool_getObjects(
			self, attributes: list[str] | None = None, **filter: Any
		) -> list[model.AuditSoftwareToLicensePool]: ...

	def __init__(self, backend: ClientCacheBackend) -> None:
		self._backend = backend
		Interface.__init__(self)

	# Writing objects

	def _object_exists(self, object_type: ObjectType, obj: Any) -> bool:
		filter = {}
		for attribute in obj.getIdentAttributes():
			value = getattr(obj, attribute, None)
			filter[attribute] = [None] if value is None else value
		return bool(getattr(self._backend, f"{object_type.prefix}_getObjects")(**filter))

	def _write_object(self, object_type: ObjectType, obj: Any, update: bool) -> None:
		obj = to_object_class(obj, object_type.cls)
		write = getattr(self, f"_write_{object_type.prefix}", None)
		if write:
			write(obj, update)
		elif update:
			getattr(self._backend, f"{object_type.prefix}_updateObject")(obj)
		else:
			getattr(self._backend, f"{object_type.prefix}_insertObject")(obj)

	def _delete_objects(self, object_type: ObjectType, **filter: Any) -> None:
		filter = {key: [] if value is None else value for key, value in filter.items()}
		objs = getattr(self._backend, f"{object_type.prefix}_getObjects")(**filter)
		if objs:
			getattr(self._backend, f"{object_type.prefix}_deleteObjects")(objs)

	def _write_productOnClient(self, product_on_client: ProductOnClient, update: bool) -> None:
		# The ident of a ProductOnClient is productId and clientId, the existing object is changed
		current = self._backend.productOnClient_getObjects(productId=product_on_client.productId, clientId=product_on_client.clientId)
		if current:
			next_product_on_client = current[0].clone()
			next_product_on_client.update(product_on_client, updateWithNoneValues=not update)
		else:
			next_product_on_client = product_on_client.clone()

		if next_product_on_client.installationStatus == "installed":
			if not next_product_on_client.productVersion or not next_product_on_client.packageVersion:
				depot_id = self._get_depot_id(next_product_on_client.clientId)
				product_on_depots = self.productOnDepot_getObjects(depotId=depot_id, productId=next_product_on_client.productId)
				if not product_on_depots:
					raise BackendError(
						f"Cannot set installationStatus 'installed' for product {next_product_on_client.productId!r} "
						f"on client {next_product_on_client.clientId!r}: product/package version not set "
						f"and product not found on depot {depot_id!r}"
					)
				next_product_on_client.setProductVersion(product_on_depots[0].productVersion)
				next_product_on_client.setPackageVersion(product_on_depots[0].packageVersion)
		elif next_product_on_client.installationStatus:
			next_product_on_client.productVersion = None
			next_product_on_client.packageVersion = None

		next_product_on_client.setModificationTime(timestamp())
		self._backend.productOnClient_insertObject(next_product_on_client)

	def _write_productOnDepot(self, product_on_depot: model.ProductOnDepot, update: bool) -> None:
		if update:
			self._backend.productOnDepot_updateObject(product_on_depot)
			return
		# If a product is already on the depot (different version), the existing object is changed
		current = self._backend.productOnDepot_getObjects(productId=product_on_depot.productId, depotId=product_on_depot.depotId)
		if current:
			current[0].update(product_on_depot)
			product_on_depot = current[0]
		self._backend.productOnDepot_insertObject(product_on_depot)

	def _write_auditHardware(self, audit_hardware: model.AuditHardware, update: bool) -> None:
		# The ident of an AuditHardware contains all attributes, so it can not be updated
		self._backend.auditHardware_insertObject(audit_hardware)

	def _write_auditHardwareOnHost(self, audit_hardware_on_host: model.AuditHardwareOnHost, update: bool) -> None:
		if update:
			audit_hardware_on_host.setLastseen(timestamp())
			audit_hardware_on_host.setState(1)
			self._backend.auditHardwareOnHost_updateObject(audit_hardware_on_host)
		else:
			self._backend.auditHardwareOnHost_insertObject(audit_hardware_on_host)

	# Backend

	def accessControl_authenticated(self) -> bool:
		return True

	def backend_info(self) -> dict[str, Any]:
		return self._backend.backend_info()

	def backend_getLicensingInfo(
		self, licenses: bool = False, legacy_modules: bool = False, dates: bool = False, allow_cache: bool = True
	) -> dict[str, Any]:
		return self._backend.backend_getLicensingInfo(
			licenses=licenses, legacy_modules=legacy_modules, dates=dates, allow_cache=allow_cache
		)

	def backend_getSystemConfiguration(self) -> dict[str, Any]:
		# Logs are not stored while offline, the values mirror the opsiconfd defaults and are used by clients to limit log size
		return {
			"log": {
				"size_limit": 5_000_000,
				"keep_rotated": 0,
				"types": ["bootimage", "clientconnect", "instlog", "opsiconfd", "userlogin", "winpe"],
			}
		}

	def backend_getInterface(self) -> list[dict[str, Any]]:
		return self._interface_list

	def backend_exit(self) -> None:
		return

	def log_write(self, logType: str, data: str, objectId: str | None = None, append: bool = False) -> None:
		self._backend.log_write(logType, data, objectId, append)

	def user_getCredentials(self, username: str = "pcpatch", hostId: str | None = None) -> dict[str, str]:
		return self._backend.user_getCredentials(username, hostId)

	def user_setCredentials(self, username: str, password: str) -> None:
		self._backend.user_setCredentials(username, password)

	def auditHardware_getConfig(self, language: str | None = None) -> list[dict[str, Any]]:
		return self._backend.auditHardware_getConfig(language)

	def configState_getValues(
		self,
		config_ids: list[str] | str | None = None,
		object_ids: list[str] | str | None = None,
		with_defaults: bool = True,
	) -> dict[str, dict[str, list[Any]]]:
		return self._backend.configState_getValues(config_ids, object_ids, with_defaults)

	def productPropertyState_getValues(
		self,
		product_ids: list[str] | str | None = None,
		property_ids: list[str] | str | None = None,
		object_ids: list[str] | str | None = None,
		with_defaults: bool = True,
	) -> dict[str, dict[str, dict[str, list[Any]]]]:
		return self._backend.productPropertyState_getValues(product_ids, property_ids, object_ids, with_defaults)

	# Clients and depots

	def configState_getClientToDepotserver(
		self,
		depotIds: list[str] | str | None = None,
		clientIds: list[str] | str | None = None,
		masterOnly: bool = True,
		productIds: list[str] | str | None = None,
	) -> list[dict[str, Any]]:
		"""
		Get a mapping of clients and depots.
		The cache knows only one depot per client, so `alternativeDepotIds` is always empty.
		"""
		depot_ids = set(self.host_getIdents(type="OpsiDepotserver", id=to_list(depotIds or [])))
		client_ids = self.host_getIdents(type="OpsiClient", id=to_list(clientIds or []))
		if not depot_ids or not client_ids:
			return []

		default_depot_id = ""
		for config in self._backend.config_getObjects(id="clientconfig.depot.id"):
			default_depot_id = (config.defaultValues or [""])[0]

		depot_id_by_client_id = dict.fromkeys(client_ids, default_depot_id)
		for config_state in self._backend.configState_getObjects(configId="clientconfig.depot.id", objectId=client_ids):
			if config_state.values and config_state.values[0]:
				depot_id_by_client_id[config_state.objectId] = config_state.values[0]

		result = []
		for client_id, depot_id in depot_id_by_client_id.items():
			if not depot_id:
				logger.error("No depot server configured for client %s", client_id)
			elif depot_id in depot_ids:
				result.append({"depotId": depot_id, "clientId": client_id, "alternativeDepotIds": []})
		return result

	def _get_depot_id(self, client_id: str) -> str:
		client_id = to_host_id(client_id)
		for client_to_depotserver in self.configState_getClientToDepotserver(clientIds=client_id):
			if client_to_depotserver["clientId"] == client_id:
				return client_to_depotserver["depotId"]
		raise BackendConfigurationError(f"Failed to get depot server for client {client_id!r}")

	def getDepotId(self, clientId: str) -> str:
		return self._get_depot_id(clientId)

	def getDomain(self) -> str:
		return ".".join(self._backend.clientId.split(".")[1:]).lower()

	# Products

	def getProduct_hash(self, productId: str, depotId: str | None = None) -> dict[str, Any]:
		if depotId:
			product_on_depots = self.productOnDepot_getObjects(productId=productId, depotId=depotId)
			if not product_on_depots:
				raise BackendMissingDataError(f"No product with id {productId!r} on depot {depotId!r} found")
			products = self.product_getObjects(
				id=product_on_depots[0].productId,
				productVersion=product_on_depots[0].productVersion,
				packageVersion=product_on_depots[0].packageVersion,
			)
		else:
			products = self.product_getObjects(id=productId)
		if not products:
			raise BackendMissingDataError(f"No product with id {productId!r} found")

		result = products[0].toHash()
		result["productId"] = result.pop("id")
		product_type = result.pop("type")
		if product_type not in ("LocalbootProduct", "NetbootProduct"):
			raise BackendBadValueError(f"Unknown product type {product_type}")
		result["productType"] = "localboot" if product_type == "LocalbootProduct" else "netboot"
		return {key: "" if value is None else value for key, value in result.items()}

	def getProductOrdering(self, depotId: str, sortAlgorithm: str | None = None) -> dict[str, list]:
		if sortAlgorithm and sortAlgorithm != "algorithm1":
			raise ValueError(f"Invalid sort algorithm {sortAlgorithm!r}")

		products_by_id_and_version: dict[tuple[str, str, str], LocalbootProduct] = {}
		for product in self.product_getObjects(type="LocalbootProduct"):
			products_by_id_and_version[(product.id, product.productVersion, product.packageVersion)] = product  # ty: ignore[invalid-assignment]

		product_ids = []
		product_on_clients = []
		for product_on_depot in self.productOnDepot_getObjects(depotId=depotId, productType="LocalbootProduct"):
			product = products_by_id_and_version.get(
				(product_on_depot.productId, product_on_depot.productVersion, product_on_depot.packageVersion)
			)
			if not product:
				continue

			product_ids.append(product.id)

			for action in ("setup", "always", "once", "custom", "uninstall"):
				if getattr(product, f"{action}Script"):
					product_on_clients.append(
						ProductOnClient(
							productId=product_on_depot.productId,
							productType=product_on_depot.productType,
							clientId=depotId,
							installationStatus="not_installed",
							actionRequest=action,
						)
					)
					break

		product_ids.sort()
		sorted_ids = [
			poc.productId
			for actions in self.get_product_action_groups(product_on_clients).values()
			for a in actions
			for poc in a.product_on_clients
		]
		return {"not_sorted": product_ids, "sorted": sorted_ids}

	def productOnClient_addDependencies(self, productOnClients: list[ProductOnClient]) -> list[ProductOnClient]:
		"""
		Takes a list of ProductOnClient objects.
		Adds ProductOnClient objects that are needed to fulfill the ProductDependencies.
		Other ProductOnClient objects are read from the backend to check if dependencies are already fulfilled.
		Returns the expanded list of ProductOnClient objects in the order in which the actions must be processed
		(like productOnClient_generateSequence would do).
		"""
		return [
			poc
			for group in self.get_product_action_groups(to_object_class_list(productOnClients, ProductOnClient)).values()
			for g in group
			for poc in g.product_on_clients
		]

	def productOnClient_generateSequence(self, productOnClients: list[ProductOnClient]) -> list[ProductOnClient]:
		"""
		Takes a list of ProductOnClient objects.
		Returns the same list of in the order in which the actions must be processed.
		Please also check if `productOnClient_addDependencies` is more suitable.
		"""
		productOnClients = to_object_class_list(productOnClients, ProductOnClient)
		product_ids_by_client_id: dict[str, set[str]] = {}
		for poc in productOnClients:
			product_ids_by_client_id.setdefault(poc.clientId, set()).add(poc.productId)

		return [
			poc
			for group in self.get_product_action_groups(productOnClients).values()
			for g in group
			for poc in g.product_on_clients
			if poc.productId in product_ids_by_client_id.get(poc.clientId, ())
		]

	def productOnClient_getObjectsWithSequence(self, attributes: list[str] | None = None, **filter: Any) -> list[ProductOnClient]:
		"""
		Like productOnClient_getObjects, but return objects in order and with attribute actionSequence set.
		Will not add dependent ProductOnClients!
		If attributes are passed and `actionSequence` is not included in the list of attributes,
		the method behaves like `productOnClient_getObjects` (which is faster).
		"""
		if attributes and "actionSequence" not in attributes:
			return self.productOnClient_getObjects(attributes, **filter)

		product_on_clients = self.productOnClient_getObjects(attributes, **filter)
		action_requests = {(poc.clientId, poc.productId): poc.actionRequest for poc in product_on_clients}
		product_on_clients = self.productOnClient_generateSequence(product_on_clients)
		for poc in product_on_clients:
			if action_request := action_requests.get((poc.clientId, poc.productId)):
				poc.actionRequest = action_request
				if action_request == "none":
					poc.actionSequence = -1
		return product_on_clients

	def productOnClient_getActionGroups(self, clientId: str) -> list[dict[str, Any]]:
		"""
		Get product action groups of action requests set for a client.
		"""
		action_groups: list[dict] = []
		for group in self.get_product_action_groups(self.productOnClient_getObjects(clientId=clientId)).get(clientId, []):
			group.product_on_clients = [  # ty: ignore[invalid-assignment]
				poc.to_hash() for poc in group.product_on_clients if poc.actionRequest and poc.actionRequest != "none"
			]
			if group.product_on_clients:
				group.dependencies = {  # ty: ignore[invalid-assignment]
					product_id: [d.to_hash() for d in dep] for product_id, dep in group.dependencies.items()
				}
				action_groups.append(group)  # ty: ignore[invalid-argument-type]
		return action_groups

	def _set_product_state(
		self,
		productId: str,
		objectId: str,
		installationStatus: str | None = None,
		actionRequest: str | None = None,
		productActionProgress: str | None = None,
	) -> None:
		installationStatus = installationStatus or None
		actionRequest = actionRequest or None
		productActionProgress = productActionProgress or None
		action_result = None
		product_version = None
		package_version = None

		client_id = to_host_id(objectId)
		depot_id = self._get_depot_id(client_id)
		product_on_depots = self.productOnDepot_getObjects(depotId=depot_id, productId=productId)
		if not product_on_depots:
			raise BackendMissingDataError(f"Product {productId!r} not found on depot {depot_id!r}")

		if actionRequest:
			productActionProgress = ""
			if actionRequest != "none":
				action_result = "none"

		if installationStatus:
			productActionProgress = ""
			if installationStatus == "failed":
				action_result = "failed"
				installationStatus = None
			elif installationStatus == "installed":
				action_result = "successful"
				product_version = product_on_depots[0].productVersion
				package_version = product_on_depots[0].packageVersion
			elif installationStatus == "installing":
				productActionProgress = installationStatus
				action_result = "none"
				installationStatus = "unknown"

		self.productOnClient_updateObjects(
			ProductOnClient(
				productId=productId,
				productType=product_on_depots[0].productType,
				clientId=client_id,
				installationStatus=installationStatus,
				actionRequest=actionRequest,
				actionProgress=productActionProgress,
				actionResult=action_result,
				productVersion=product_version,
				packageVersion=package_version,
			)
		)

	def setProductInstallationStatus(self, productId: str, objectId: str, installationStatus: str) -> None:
		self._set_product_state(productId=productId, objectId=objectId, installationStatus=installationStatus)

	def setProductActionProgress(self, productId: str, hostId: str, productActionProgress: str) -> None:
		self._set_product_state(productId=productId, objectId=hostId, productActionProgress=productActionProgress)

	def setProductActionRequest(self, productId: str, clientId: str, actionRequest: str) -> None:
		self._set_product_state(productId=productId, objectId=clientId, actionRequest=actionRequest)

	def setProductActionRequestWithDependencies(self, productId: str, clientId: str, actionRequest: str) -> None:
		"""
		Set the action request `actionRequest` for product with id `productId` on client `clientId`.
		Product actions needed to fulfill the dependencies are set too.
		"""
		productId = to_product_id(productId)
		clientId = to_host_id(clientId)
		depot_id = self._get_depot_id(clientId)
		product_on_depots = self.productOnDepot_getObjects(depotId=depot_id, productId=productId)
		if not product_on_depots:
			raise BackendMissingDataError(f"Product {productId!r} not found on depot {depot_id!r}")

		product_on_clients = self.productOnClient_getObjects(clientId=clientId, productId=productId)
		if product_on_clients:
			product_on_client = product_on_clients[0]
			product_on_client.actionRequest = actionRequest or "none"
		else:
			product_on_client = ProductOnClient(
				productId=productId,
				productType=product_on_depots[0].productType,
				clientId=clientId,
				installationStatus="not_installed",
				actionRequest=actionRequest or "none",
			)

		self.productOnClient_updateObjects(self.productOnClient_addDependencies([product_on_client]))

	def setProductProperties(self, productId: str, properties: dict[str, Any], objectId: str | None = None) -> None:
		"""
		Create or modify ProductPropertyStates of the object `objectId`, by default the client of the cache.
		"""
		objectId = to_host_id(objectId or self._backend.clientId)
		product_properties = {
			prop.propertyId: prop
			for prop in self.productProperty_getObjects(productId=productId, propertyId=[to_product_property_id(p) for p in properties])
		}

		product_property_states = []
		for property_id, value in properties.items():
			product_property = product_properties.get(to_product_property_id(property_id))
			if not product_property:
				raise BackendMissingDataError(f"Property with id {property_id!r} not found for product {productId!r}!")

			if isinstance(product_property, model.BoolProductProperty):
				values = [to_bool(value)]
			elif isinstance(product_property, model.UnicodeProductProperty):
				values = to_string_list(value)
				if not product_property.getMultiValue() and len(values) > 1:
					raise ValueError(f"Property {property_id!r} is not multivalue but new values {values!r} are!")
			else:
				raise TypeError(f"Property type of {product_property.__class__!r} currently unhandled")

			product_property_states.append(
				ProductPropertyState(productId=productId, propertyId=product_property.propertyId, objectId=objectId, values=values)
			)

		self.productPropertyState_createObjects(product_property_states)

	def setProductProperty(self, productId: str, propertyId: str, value: Any, objectId: str | None = None) -> None:
		"""
		Create or modify a ProductPropertyState of the object `objectId`, by default the client of the cache.
		"""
		self.setProductProperties(productId, {propertyId: value}, objectId)

	# Licenses and audit data

	def _get_license_pool_id(self, productId: str = "", windowsSoftwareId: str = "") -> str:
		if productId:
			license_pool_ids = self.licensePool_getIdents(productIds=to_product_id(productId))
		elif windowsSoftwareId:
			license_pool_ids = []
			for audit_software in self.auditSoftware_getObjects(windowsSoftwareId=to_string(windowsSoftwareId)):
				audit_software_to_license_pools = self.auditSoftwareToLicensePool_getObjects(
					name=audit_software.name,
					version=audit_software.version,
					subVersion=audit_software.subVersion,
					language=audit_software.language,
					architecture=audit_software.architecture,
				)
				if audit_software_to_license_pools:
					license_pool_ids.append(audit_software_to_license_pools[0].licensePoolId)
		else:
			raise ValueError("You have to specify one of: licensePoolId, productId, windowsSoftwareId")

		if not license_pool_ids:
			raise OpsiLicenseConfigurationError(
				f"No license pool for product id {productId!r}, windowsSoftwareId {windowsSoftwareId!r} found"
			)
		if len(license_pool_ids) > 1:
			raise OpsiLicenseConfigurationError(
				f"Multiple license pools for product id {productId!r}, windowsSoftwareId {windowsSoftwareId!r} found: {license_pool_ids}"
			)
		return license_pool_ids[0]

	def licenseOnClient_getOrCreateObject(
		self,
		clientId: str,
		licensePoolId: str | None = None,
		productId: str | None = None,
		windowsSoftwareId: str | None = None,
	) -> model.LicenseOnClient:
		"""
		Get the license assigned to the client.
		The cache can not assign new licenses, because the number of licenses in use is unknown,
		licenses are assigned when the cache is synced from the service.
		"""
		clientId = to_host_id(clientId)
		licensePoolId = (
			to_license_pool_id(licensePoolId) if licensePoolId else self._get_license_pool_id(productId or "", windowsSoftwareId or "")
		)
		if not self.licensePool_getIdents(id=licensePoolId):
			raise OpsiLicenseConfigurationError(f"License pool {licensePoolId!r} not found")

		license_on_clients = self._backend.licenseOnClient_getObjects(licensePoolId=licensePoolId, clientId=clientId)
		if not license_on_clients:
			raise OpsiLicenseMissingError(f"No license assigned to client {clientId!r} for license pool {licensePoolId!r}")
		return license_on_clients[0]

	def deleteSoftwareLicenseUsage(
		self,
		hostId: str,
		softwareLicenseId: str | None = None,
		licensePoolId: str | None = None,
		productId: str = "",
		windowsSoftwareId: str = "",
	) -> None:
		self.licenseOnClient_delete(
			softwareLicenseId=softwareLicenseId or None,
			licensePoolId=licensePoolId or self._get_license_pool_id(productId, windowsSoftwareId),
			clientId=hostId,
		)

	def auditSoftwareOnClient_setObsolete(self, clientId: list[str] | str) -> None:
		self.auditSoftwareOnClient_deleteObjects(self._backend.auditSoftwareOnClient_getObjects(clientId=to_list(clientId)))

	def auditHardwareOnHost_setObsolete(self, hostId: list[str] | str) -> None:
		self.auditHardwareOnHost_deleteObjects(self._backend.auditHardwareOnHost_getObjects(hostId=to_list(hostId)))


for _object_type in OBJECT_TYPES:
	for _name, _function in _create_object_methods(_object_type).items():
		setattr(CacheServiceRPC, _name, _function)
