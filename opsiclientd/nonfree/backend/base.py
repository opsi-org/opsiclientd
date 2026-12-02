# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.

"""
Base classes for the config data backends used by the cache service.
"""

from __future__ import annotations

import inspect
import json
import os
import re
from types import TracebackType
from typing import Any, ClassVar, Self

from opsi.crypt.blowfish import blowfish_decrypt, blowfish_encrypt
from opsi.exception import BackendBadValueError, BackendMissingDataError, BackendReferentialIntegrityError
from opsi.logging import get_logger, secret_filter
from opsi.opsi.service.model.object import (
	AuditHardware,
	AuditHardwareOnHost,
	AuditSoftware,
	AuditSoftwareOnClient,
	AuditSoftwareToLicensePool,
	Config,
	ConfigState,
	Group,
	Host,
	LicenseContract,
	LicenseOnClient,
	LicensePool,
	ObjectToGroup,
	OpsiClient,
	OpsiDepotserver,
	Product,
	ProductDependency,
	ProductOnClient,
	ProductOnDepot,
	ProductProperty,
	ProductPropertyState,
	SoftwareLicense,
	SoftwareLicenseToLicensePool,
	get_possible_class_attributes,
)
from opsi.opsi.service.model.type import to_filename, to_host_id, to_object_class, to_object_class_list, to_string, to_string_lower
from opsi.system.network import get_fqdn

__all__ = ("Backend", "BackendModificationListener", "ConfigDataBackend", "ModificationTrackingBackend", "get_function_signature_and_args")

logger = get_logger()

_PASSWD_LINE_REGEX = re.compile(r"^\s*([^:]+)\s*:\s*(\S+)\s*$")


def get_function_signature_and_args(function: Any) -> tuple[str, str]:
	"""
	Inspects `function` and returns the function signature and arguments.
	"""
	sig = str(inspect.signature(function)).replace("(self, ", "(").replace("(self)", "()")
	sig = sig.replace("NoneType", "None")
	spec = inspect.getfullargspec(function)
	args = [f"{arg}={arg}" for arg in spec.args if arg != "self"]
	if spec.varargs:
		args.append(f"*{spec.varargs}")
	if spec.varkw:
		args.append(f"**{spec.varkw}")
	return sig, ", ".join(args)


class BackendModificationListener:
	"""
	Listener for modifications of a ModificationTrackingBackend.
	The methods should return immediately.
	"""

	def objectInserted(self, backend: Backend, obj: Any) -> None:
		pass

	def objectUpdated(self, backend: Backend, obj: Any) -> None:
		pass

	def objectsDeleted(self, backend: Backend, objs: list[Any]) -> None:
		pass

	def backendModified(self, backend: Backend) -> None:
		pass


class Backend:
	"""
	Base backend.
	"""

	option_defaults: ClassVar[dict[str, Any]] = {}

	def __init__(self, **kwargs: Any) -> None:
		"""
		Constructor that only accepts keyword arguments.

		:param name: Name of the backend.
		:param context: Context backend. Calling backend methods from
			other backend methods is done by using the context backend.
			This defaults to ``self``.
		"""
		self._name: str | None = None
		self._context: Any = self
		self._options: dict[str, Any] = dict(self.option_defaults)

		for option, value in kwargs.items():
			option = option.lower()
			if option == "name":
				self._name = value
			elif option == "context":
				self._context = value

	def __enter__(self) -> Self:
		return self

	def __exit__(self, exc_type: type[BaseException] | None, exc_value: BaseException | None, traceback: TracebackType | None) -> None:
		self.backend_exit()

	def __repr__(self) -> str:
		if self._name:
			return f"<{self.__class__.__name__}(name='{self._name}')>"
		return f"<{self.__class__.__name__}()>"

	def _setContext(self, context: Any) -> None:
		"""Setting the context backend."""
		self._context = context

	def backend_setOptions(self, options: dict[str, Any]) -> None:
		"""
		Change the behaviour of the backend.
		Unknown options and options with a wrong type will be ignored.
		"""
		for key, value in options.items():
			if key not in self._options:
				continue

			if not isinstance(value, self._options[key].__class__):
				logger.debug("Wrong type %s for option %s, expecting type %s", type(value), key, type(self._options[key]))
				continue

			self._options[key] = value

	def backend_getOptions(self) -> dict[str, Any]:
		"""
		Get the current backend options.
		"""
		return dict(self._options)

	def backend_exit(self) -> None:
		"""
		Exit the backend.

		This method should be used to close connections or clean up used resources.
		"""


class ConfigDataBackend(Backend):
	"""
	Base class for backends holding data.

	These backends should keep data integrity intact but not alter the data.
	"""

	option_defaults: ClassVar[dict[str, Any]] = {
		**Backend.option_defaults,
		"additionalReferentialIntegrityChecks": True,
	}

	def __init__(self, **kwargs: Any) -> None:
		"""
		Keyword arguments can differ between implementations.

		:param audithardwareconfigfile: Location of the hardware audit configuration file (json).
		:param opsipasswdfile: Location of opsis own passwd file.
		:param depotid: Id of the current depot.
		"""
		Backend.__init__(self, **kwargs)
		self._auditHardwareConfigFile = ""
		self._opsiPasswdFile = ""
		depotId: str | None = None

		for option, value in kwargs.items():
			option = option.lower().replace("_", "")
			if option == "audithardwareconfigfile":
				self._auditHardwareConfigFile = to_filename(value)
			elif option == "opsipasswdfile":
				self._opsiPasswdFile = to_filename(value)
			elif option in ("depotid", "serverid"):
				depotId = value

		self._depotId: str | None = to_host_id(depotId or get_fqdn())

	def _getUnstoredAttributes(self, objectClass: type) -> set[str]:
		"""
		Attributes of the object class that this backend cannot store.

		Objects read from the backend do not have the original values of these attributes.
		"""
		return set()

	def _testFilterAndAttributes(self, Class: type, attributes: list[str] | str | None, **filter: Any) -> None:
		if not attributes:
			if not filter:
				return

			attributes = []

		possibleAttributes = get_possible_class_attributes(Class)

		for attribute in [attributes] if isinstance(attributes, str) else attributes:
			if attribute not in possibleAttributes:
				raise BackendBadValueError(f"Class {Class} has no attribute '{attribute}'")

		for attribute in filter:
			if attribute not in possibleAttributes:
				raise BackendBadValueError(f"Class {Class} has no attribute '{attribute}'")

	def backend_createBase(self) -> None:
		"""
		Setting up the base for the backend to store its data.

		This can be something like creating a directory structure to setting up a database.
		"""

	def backend_deleteBase(self) -> None:
		"""
		Deleting the base of the backend.

		This is the place to undo all the things that were created by *backend_createBase*.
		"""

	def _readPasswdLines(self) -> list[str]:
		try:
			with open(self._opsiPasswdFile, "r", encoding="utf-8") as file:
				return [line.rstrip("\r\n") for line in file]
		except FileNotFoundError:
			return []

	def user_getCredentials(self, username: str = "pcpatch", hostId: str | None = None) -> dict[str, str]:
		"""
		Get the credentials of an opsi user.
		The information is stored in the opsi passwd file.

		:param hostId: Optional value that should be the calling host.
		:return: Dict with the keys *password* and *rsaPrivateKey*.
			If this is called with an valid hostId the data will be encrypted with the opsi host key.
		"""
		username = to_string_lower(username)
		if hostId:
			hostId = to_host_id(hostId)

		result = {"password": "", "rsaPrivateKey": ""}

		for line in self._readPasswdLines():
			if line.lstrip().startswith(("#", ";")):
				continue
			match = _PASSWD_LINE_REGEX.search(line)
			if match and match.group(1) == username:
				result["password"] = match.group(2)
				break

		if not result["password"]:
			raise BackendMissingDataError(f"Username '{username}' not found in '{self._opsiPasswdFile}'")

		depots: list[Any] = self.host_getObjects(id=self._depotId)
		if not depots:
			raise BackendMissingDataError(f"Depot '{self._depotId}'' not found in backend")
		depot = depots[0]
		if not depot.opsiHostKey:
			raise BackendMissingDataError(f"Host key for depot '{self._depotId}' not found")

		result["password"] = blowfish_decrypt(depot.opsiHostKey, result["password"])

		if hostId:
			host = self._context.host_getObjects(id=hostId)
			try:
				host = host[0]
			except IndexError as err:
				raise BackendMissingDataError(f"Host '{hostId}' not found in backend") from err

			result["password"] = blowfish_encrypt(host.opsiHostKey, result["password"])

		return result

	def user_setCredentials(self, username: str, password: str) -> None:
		"""
		Set the password of an opsi user.
		The information is stored in the opsi passwd file.
		The password will be encrypted with the opsi host key of the depot where the method is.
		"""
		username = to_string_lower(username)
		password = to_string(password)
		secret_filter.add_secrets(password)

		if '"' in password:
			raise ValueError("Character '\"' not allowed in password")

		try:
			depot = self._context.host_getObjects(id=self._depotId)
			depot = depot[0]
		except IndexError as err:
			raise BackendMissingDataError(f"Depot {self._depotId} not found in backend {self._context}") from err

		encodedPassword = blowfish_encrypt(depot.opsiHostKey, password)

		lines = []
		for line in self._readPasswdLines():
			match = _PASSWD_LINE_REGEX.search(line)
			if not match or match.group(1) != username:
				lines.append(line.rstrip())

		lines.append(f"{username}:{encodedPassword}")
		with open(self._opsiPasswdFile, "w", encoding="utf-8") as file:
			file.writelines(f"{line}\n" for line in lines)

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   Hosts                                                                                     -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def host_insertObject(self, host: Host) -> None:
		host = to_object_class(host, Host)
		host.setDefaults()

	def host_updateObject(self, host: Host) -> None:
		host = to_object_class(host, Host)

	def host_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.host_getObjects(attributes, **filter)]

	def host_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[Host]:
		self._testFilterAndAttributes(Host, attributes, **filter)
		return []

	def host_deleteObjects(self, hosts: list[Host]) -> None:
		for host in to_object_class_list(hosts, Host):
			# Remove from groups
			self._context.objectToGroup_deleteObjects(self._context.objectToGroup_getObjects(groupType="HostGroup", objectId=host.id))

			if isinstance(host, OpsiClient):
				# Remove product states
				self._context.productOnClient_deleteObjects(self._context.productOnClient_getObjects(clientId=host.id))
			elif isinstance(host, OpsiDepotserver):
				# This is also true for OpsiConfigservers
				# Remove products
				self._context.productOnDepot_deleteObjects(self._context.productOnDepot_getObjects(depotId=host.id))
			# Remove product property states
			self._context.productPropertyState_deleteObjects(self._context.productPropertyState_getObjects(objectId=host.id))
			# Remove config states
			self._context.configState_deleteObjects(self._context.configState_getObjects(objectId=host.id))

			if isinstance(host, OpsiClient):
				# Remove audit softwares
				self._context.auditSoftwareOnClient_deleteObjects(self._context.auditSoftwareOnClient_getObjects(clientId=host.id))

			# Remove audit hardwares
			self._context.auditHardwareOnHost_deleteObjects(self._context.auditHardwareOnHost_getObjects(hostId=host.id))

			if isinstance(host, OpsiClient):
				# Free software licenses
				self._context.licenseOnClient_deleteObjects(self._context.licenseOnClient_getObjects(clientId=host.id))

				softwareLicenses = self._context.softwareLicense_getObjects(boundToHost=host.id) or []
				for softwareLicense in softwareLicenses:
					softwareLicense.boundToHost = None
					self._context.softwareLicense_insertObject(softwareLicense)

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   Configs                                                                                   -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def config_insertObject(self, config: Config) -> None:
		config = to_object_class(config, Config)
		config.setDefaults()

	def config_updateObject(self, config: Config) -> None:
		config = to_object_class(config, Config)

	def config_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.config_getObjects(attributes, **filter)]

	def config_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[Config]:
		self._testFilterAndAttributes(Config, attributes, **filter)
		return []

	def config_deleteObjects(self, configs: list[Config]) -> None:
		ids = [config.id for config in to_object_class_list(configs, Config)]

		if ids:
			self._context.configState_deleteObjects(self._context.configState_getObjects(configId=ids, objectId=[]))

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   ConfigStates                                                                              -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def configState_insertObject(self, configState: ConfigState) -> None:
		configState = to_object_class(configState, ConfigState)
		configState.setDefaults()

		if self._options["additionalReferentialIntegrityChecks"]:
			configIds = [config.id for config in self._context.config_getObjects(attributes=["id"])]

			if configState.configId not in configIds:
				raise BackendReferentialIntegrityError(f"Config with id '{configState.configId}' not found")

	def configState_updateObject(self, configState: ConfigState) -> None:
		configState = to_object_class(configState, ConfigState)

	def configState_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.configState_getObjects(attributes, **filter)]

	def configState_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[ConfigState]:
		self._testFilterAndAttributes(ConfigState, attributes, **filter)
		return []

	def configState_deleteObjects(self, configStates: list[ConfigState]) -> None:
		pass

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   Products                                                                                  -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def product_insertObject(self, product: Product) -> None:
		product = to_object_class(product, Product)
		product.setDefaults()

	def product_updateObject(self, product: Product) -> None:
		product = to_object_class(product, Product)

	def product_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.product_getObjects(attributes, **filter)]

	def product_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[Product]:
		self._testFilterAndAttributes(Product, attributes, **filter)
		return []

	def product_deleteObjects(self, products: list[Product]) -> None:
		productByIdAndVersion: dict[str, dict[str, list[str]]] = {}
		for product in to_object_class_list(products, Product):
			productByIdAndVersion.setdefault(product.id, {}).setdefault(product.productVersion, []).append(product.packageVersion)

			self._context.productProperty_deleteObjects(
				self._context.productProperty_getObjects(
					productId=product.id,
					productVersion=product.productVersion,
					packageVersion=product.packageVersion,
				)
			)
			self._context.productDependency_deleteObjects(
				self._context.productDependency_getObjects(
					productId=product.id,
					productVersion=product.productVersion,
					packageVersion=product.packageVersion,
				)
			)
			self._context.productOnDepot_deleteObjects(
				self._context.productOnDepot_getObjects(
					productId=product.id,
					productVersion=product.productVersion,
					packageVersion=product.packageVersion,
				)
			)

		for productId, versions in productByIdAndVersion.items():
			allProductVersWillBeDeleted = True
			for product in self._context.product_getObjects(attributes=["id", "productVersion", "packageVersion"], id=productId):
				if product.packageVersion not in versions.get(product.productVersion, []):
					allProductVersWillBeDeleted = False
					break

			if not allProductVersWillBeDeleted:
				continue

			# Remove from groups, when allProductVerionsWillBeDelted
			self._context.objectToGroup_deleteObjects(self._context.objectToGroup_getObjects(groupType="ProductGroup", objectId=productId))
			self._context.productOnClient_deleteObjects(self._context.productOnClient_getObjects(productId=productId))
			self._context.productPropertyState_deleteObjects(self._context.productPropertyState_getObjects(productId=productId))

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   ProductProperties                                                                         -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def _checkProductExists(self, productId: str, productVersion: str, packageVersion: str) -> None:
		if not self._context.product_getObjects(
			attributes=["id", "productVersion", "packageVersion"],
			id=productId,
			productVersion=productVersion,
			packageVersion=packageVersion,
		):
			raise BackendReferentialIntegrityError(
				f"Product with id '{productId}', productVersion '{productVersion}', packageVersion '{packageVersion}' not found"
			)

	def productProperty_insertObject(self, productProperty: ProductProperty) -> None:
		productProperty = to_object_class(productProperty, ProductProperty)
		productProperty.setDefaults()

		if self._options["additionalReferentialIntegrityChecks"]:
			self._checkProductExists(productProperty.productId, productProperty.productVersion, productProperty.packageVersion)

	def productProperty_updateObject(self, productProperty: ProductProperty) -> None:
		productProperty = to_object_class(productProperty, ProductProperty)

	def productProperty_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.productProperty_getObjects(attributes, **filter)]

	def productProperty_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[ProductProperty]:
		self._testFilterAndAttributes(ProductProperty, attributes, **filter)
		return []

	def productProperty_deleteObjects(self, productProperties: list[ProductProperty]) -> None:
		pass

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   ProductDependencies                                                                       -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def productDependency_insertObject(self, productDependency: ProductDependency) -> None:
		productDependency = to_object_class(productDependency, ProductDependency)
		productDependency.setDefaults()
		if not productDependency.getRequiredAction() and not productDependency.getRequiredInstallationStatus():
			raise BackendBadValueError("Either a required action or a required installation status must be given")
		if self._options["additionalReferentialIntegrityChecks"]:
			self._checkProductExists(productDependency.productId, productDependency.productVersion, productDependency.packageVersion)

	def productDependency_updateObject(self, productDependency: ProductDependency) -> None:
		productDependency = to_object_class(productDependency, ProductDependency)

	def productDependency_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.productDependency_getObjects(attributes, **filter)]

	def productDependency_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[ProductDependency]:
		self._testFilterAndAttributes(ProductDependency, attributes, **filter)
		return []

	def productDependency_deleteObjects(self, productDependencies: list[ProductDependency]) -> None:
		pass

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   ProductOnDepots                                                                           -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def productOnDepot_insertObject(self, productOnDepot: ProductOnDepot) -> None:
		productOnDepot = to_object_class(productOnDepot, ProductOnDepot)
		productOnDepot.setDefaults()

		if self._options["additionalReferentialIntegrityChecks"]:
			self._checkProductExists(productOnDepot.productId, productOnDepot.productVersion, productOnDepot.packageVersion)

	def productOnDepot_updateObject(self, productOnDepot: ProductOnDepot) -> None:
		productOnDepot = to_object_class(productOnDepot, ProductOnDepot)

		if self._options["additionalReferentialIntegrityChecks"]:
			self._checkProductExists(productOnDepot.productId, productOnDepot.productVersion, productOnDepot.packageVersion)

	def productOnDepot_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.productOnDepot_getObjects(attributes, **filter)]

	def productOnDepot_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[ProductOnDepot]:
		self._testFilterAndAttributes(ProductOnDepot, attributes, **filter)
		return []

	def productOnDepot_deleteObjects(self, productOnDepots: list[ProductOnDepot]) -> None:
		pass

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   ProductOnClients                                                                          -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def productOnClient_insertObject(self, productOnClient: ProductOnClient) -> None:
		productOnClient = to_object_class(productOnClient, ProductOnClient)
		productOnClient.setDefaults()

		if (productOnClient.installationStatus == "installed") and (
			not productOnClient.productVersion or not productOnClient.packageVersion
		):
			raise BackendReferentialIntegrityError(
				f"Cannot set installationStatus for product '{productOnClient.productId}'"
				f", client '{productOnClient.clientId}' to 'installed' without productVersion and packageVersion"
			)

		if productOnClient.installationStatus != "installed":
			productOnClient.productVersion = None
			productOnClient.packageVersion = None

	def productOnClient_updateObject(self, productOnClient: ProductOnClient) -> None:
		productOnClient = to_object_class(productOnClient, ProductOnClient)

	def productOnClient_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.productOnClient_getObjects(attributes, **filter)]

	def productOnClient_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[ProductOnClient]:
		self._testFilterAndAttributes(ProductOnClient, attributes, **filter)
		return []

	def productOnClient_deleteObjects(self, productOnClients: list[ProductOnClient]) -> None:
		pass

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   ProductPropertyStates                                                                     -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def productPropertyState_insertObject(self, productPropertyState: ProductPropertyState) -> None:
		productPropertyState = to_object_class(productPropertyState, ProductPropertyState)
		productPropertyState.setDefaults()

		if self._options["additionalReferentialIntegrityChecks"] and not self._context.productProperty_getObjects(
			attributes=["productId", "propertyId"],
			productId=productPropertyState.productId,
			propertyId=productPropertyState.propertyId,
		):
			raise BackendReferentialIntegrityError(
				f"ProductProperty with id '{productPropertyState.propertyId}' for product '{productPropertyState.productId}' not found"
			)

	def productPropertyState_updateObject(self, productPropertyState: ProductPropertyState) -> None:
		productPropertyState = to_object_class(productPropertyState, ProductPropertyState)

	def productPropertyState_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.productPropertyState_getObjects(attributes, **filter)]

	def productPropertyState_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[ProductPropertyState]:
		self._testFilterAndAttributes(ProductPropertyState, attributes, **filter)
		return []

	def productPropertyState_deleteObjects(self, productPropertyStates: list[ProductPropertyState]) -> None:
		pass

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   Groups                                                                                    -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def group_insertObject(self, group: Group) -> None:
		group = to_object_class(group, Group)
		group.setDefaults()

		if (
			self._options["additionalReferentialIntegrityChecks"]
			and group.parentGroupId
			and not self._context.group_getObjects(attributes=["id"], id=group.parentGroupId)
		):
			raise BackendReferentialIntegrityError(f"Parent group '{group.parentGroupId}' of group '{group.id}' not found")

	def group_updateObject(self, group: Group) -> None:
		group = to_object_class(group, Group)

	def group_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.group_getObjects(attributes, **filter)]

	def group_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[Group]:
		self._testFilterAndAttributes(Group, attributes, **filter)
		return []

	def group_deleteObjects(self, groups: list[Group]) -> None:
		for group in to_object_class_list(groups, Group):
			matchingMappings = self._context.objectToGroup_getObjects(groupType=group.getType(), groupId=group.id)
			self._context.objectToGroup_deleteObjects(matchingMappings)

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   ObjectToGroups                                                                            -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def objectToGroup_insertObject(self, objectToGroup: ObjectToGroup) -> None:
		objectToGroup = to_object_class(objectToGroup, ObjectToGroup)
		objectToGroup.setDefaults()

	def objectToGroup_updateObject(self, objectToGroup: ObjectToGroup) -> None:
		objectToGroup = to_object_class(objectToGroup, ObjectToGroup)

	def objectToGroup_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.objectToGroup_getObjects(attributes, **filter)]

	def objectToGroup_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[ObjectToGroup]:
		self._testFilterAndAttributes(ObjectToGroup, attributes, **filter)
		return []

	def objectToGroup_deleteObjects(self, objectToGroups: list[ObjectToGroup]) -> None:
		pass

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   LicenseContracts                                                                          -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def licenseContract_insertObject(self, licenseContract: LicenseContract) -> None:
		licenseContract = to_object_class(licenseContract, LicenseContract)
		licenseContract.setDefaults()

	def licenseContract_updateObject(self, licenseContract: LicenseContract) -> None:
		licenseContract = to_object_class(licenseContract, LicenseContract)

	def licenseContract_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.licenseContract_getObjects(attributes, **filter)]

	def licenseContract_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[LicenseContract]:
		self._testFilterAndAttributes(LicenseContract, attributes, **filter)
		return []

	def licenseContract_deleteObjects(self, licenseContracts: list[LicenseContract]) -> None:
		pass

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   SoftwareLicenses                                                                          -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def softwareLicense_insertObject(self, softwareLicense: SoftwareLicense) -> None:
		softwareLicense = to_object_class(softwareLicense, SoftwareLicense)
		softwareLicense.setDefaults()
		if not softwareLicense.licenseContractId:
			raise BackendBadValueError("License contract missing")

		if self._options["additionalReferentialIntegrityChecks"] and not self._context.licenseContract_getObjects(
			attributes=["id"], id=softwareLicense.licenseContractId
		):
			raise BackendReferentialIntegrityError(f"License contract with id '{softwareLicense.licenseContractId}' not found")

	def softwareLicense_updateObject(self, softwareLicense: SoftwareLicense) -> None:
		softwareLicense = to_object_class(softwareLicense, SoftwareLicense)

	def softwareLicense_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.softwareLicense_getObjects(attributes, **filter)]

	def softwareLicense_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[SoftwareLicense]:
		self._testFilterAndAttributes(SoftwareLicense, attributes, **filter)
		return []

	def softwareLicense_deleteObjects(self, softwareLicenses: list[SoftwareLicense]) -> None:
		softwareLicenseIds = [softwareLicense.id for softwareLicense in to_object_class_list(softwareLicenses, SoftwareLicense)]

		self._context.softwareLicenseToLicensePool_deleteObjects(
			self._context.softwareLicenseToLicensePool_getObjects(softwareLicenseId=softwareLicenseIds)
		)

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   LicensePools                                                                              -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def licensePool_insertObject(self, licensePool: LicensePool) -> None:
		licensePool = to_object_class(licensePool, LicensePool)
		licensePool.setDefaults()

	def licensePool_updateObject(self, licensePool: LicensePool) -> None:
		licensePool = to_object_class(licensePool, LicensePool)

	def licensePool_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.licensePool_getObjects(attributes, **filter)]

	def licensePool_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[LicensePool]:
		self._testFilterAndAttributes(LicensePool, attributes, **filter)
		return []

	def licensePool_deleteObjects(self, licensePools: list[LicensePool]) -> None:
		licensePoolIds = [licensePool.id for licensePool in to_object_class_list(licensePools, LicensePool)]

		if licensePoolIds:
			softwareLicenseToLicensePools = self._context.softwareLicenseToLicensePool_getObjects(licensePoolId=licensePoolIds)
			if softwareLicenseToLicensePools:
				raise BackendReferentialIntegrityError(
					f"Refusing to delete license pool(s) {licensePoolIds}, "
					f"one ore more licenses/keys refer to pool: {softwareLicenseToLicensePools}"
				)

			self._context.auditSoftwareToLicensePool_deleteObjects(
				self._context.auditSoftwareToLicensePool_getObjects(
					name=[],
					version=[],
					subVersion=[],
					language=[],
					architecture=[],
					licensePoolId=licensePoolIds,
				)
			)

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   SoftwareLicenseToLicensePools                                                             -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def softwareLicenseToLicensePool_insertObject(self, softwareLicenseToLicensePool: SoftwareLicenseToLicensePool) -> None:
		softwareLicenseToLicensePool = to_object_class(softwareLicenseToLicensePool, SoftwareLicenseToLicensePool)
		softwareLicenseToLicensePool.setDefaults()

		if self._options["additionalReferentialIntegrityChecks"]:
			if not self._context.softwareLicense_getObjects(attributes=["id"], id=softwareLicenseToLicensePool.softwareLicenseId):
				raise BackendReferentialIntegrityError(
					f"Software license with id '{softwareLicenseToLicensePool.softwareLicenseId}' not found"
				)
			if not self._context.licensePool_getObjects(attributes=["id"], id=softwareLicenseToLicensePool.licensePoolId):
				raise BackendReferentialIntegrityError(f"License with id '{softwareLicenseToLicensePool.licensePoolId}' not found")

	def softwareLicenseToLicensePool_updateObject(self, softwareLicenseToLicensePool: SoftwareLicenseToLicensePool) -> None:
		softwareLicenseToLicensePool = to_object_class(softwareLicenseToLicensePool, SoftwareLicenseToLicensePool)

	def softwareLicenseToLicensePool_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.softwareLicenseToLicensePool_getObjects(attributes, **filter)]

	def softwareLicenseToLicensePool_getObjects(
		self, attributes: list[str] | None = None, **filter: Any
	) -> list[SoftwareLicenseToLicensePool]:
		self._testFilterAndAttributes(SoftwareLicenseToLicensePool, attributes, **filter)
		return []

	def softwareLicenseToLicensePool_deleteObjects(self, softwareLicenseToLicensePools: list[SoftwareLicenseToLicensePool]) -> None:
		softwareLicenseIds = [
			softwareLicenseToLicensePool.softwareLicenseId
			for softwareLicenseToLicensePool in to_object_class_list(softwareLicenseToLicensePools, SoftwareLicenseToLicensePool)
		]

		if softwareLicenseIds:
			licenseOnClients = self._context.licenseOnClient_getObjects(softwareLicenseId=softwareLicenseIds)
			if licenseOnClients:
				raise BackendReferentialIntegrityError(
					f"Refusing to delete softwareLicenseToLicensePool(s), one ore more licenses in use: {licenseOnClients}"
				)

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   LicenseOnClients                                                                          -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def licenseOnClient_insertObject(self, licenseOnClient: LicenseOnClient) -> None:
		licenseOnClient = to_object_class(licenseOnClient, LicenseOnClient)
		licenseOnClient.setDefaults()

	def licenseOnClient_updateObject(self, licenseOnClient: LicenseOnClient) -> None:
		licenseOnClient = to_object_class(licenseOnClient, LicenseOnClient)

	def licenseOnClient_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.licenseOnClient_getObjects(attributes, **filter)]

	def licenseOnClient_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[LicenseOnClient]:
		self._testFilterAndAttributes(LicenseOnClient, attributes, **filter)
		return []

	def licenseOnClient_deleteObjects(self, licenseOnClients: list[LicenseOnClient]) -> None:
		pass

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   AuditSoftwares                                                                            -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def auditSoftware_insertObject(self, auditSoftware: AuditSoftware) -> None:
		auditSoftware = to_object_class(auditSoftware, AuditSoftware)
		auditSoftware.setDefaults()

	def auditSoftware_updateObject(self, auditSoftware: AuditSoftware) -> None:
		auditSoftware = to_object_class(auditSoftware, AuditSoftware)

	def auditSoftware_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.auditSoftware_getObjects(attributes, **filter)]

	def auditSoftware_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[AuditSoftware]:
		self._testFilterAndAttributes(AuditSoftware, attributes, **filter)
		return []

	def auditSoftware_deleteObjects(self, auditSoftwares: list[AuditSoftware]) -> None:
		pass

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   AuditSoftwareToLicensePools                                                               -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def auditSoftwareToLicensePool_insertObject(self, auditSoftwareToLicensePool: AuditSoftwareToLicensePool) -> None:
		auditSoftwareToLicensePool = to_object_class(auditSoftwareToLicensePool, AuditSoftwareToLicensePool)
		auditSoftwareToLicensePool.setDefaults()

	def auditSoftwareToLicensePool_updateObject(self, auditSoftwareToLicensePool: AuditSoftwareToLicensePool) -> None:
		auditSoftwareToLicensePool = to_object_class(auditSoftwareToLicensePool, AuditSoftwareToLicensePool)

	def auditSoftwareToLicensePool_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.auditSoftwareToLicensePool_getObjects(attributes, **filter)]

	def auditSoftwareToLicensePool_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[AuditSoftwareToLicensePool]:
		self._testFilterAndAttributes(AuditSoftwareToLicensePool, attributes, **filter)
		return []

	def auditSoftwareToLicensePool_deleteObjects(self, auditSoftwareToLicensePools: list[AuditSoftwareToLicensePool]) -> None:
		pass

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   AuditSoftwareOnClients                                                                    -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def auditSoftwareOnClient_insertObject(self, auditSoftwareOnClient: AuditSoftwareOnClient) -> None:
		auditSoftwareOnClient = to_object_class(auditSoftwareOnClient, AuditSoftwareOnClient)
		auditSoftwareOnClient.setDefaults()

	def auditSoftwareOnClient_updateObject(self, auditSoftwareOnClient: AuditSoftwareOnClient) -> None:
		auditSoftwareOnClient = to_object_class(auditSoftwareOnClient, AuditSoftwareOnClient)

	def auditSoftwareOnClient_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.auditSoftwareOnClient_getObjects(attributes, **filter)]

	def auditSoftwareOnClient_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[AuditSoftwareOnClient]:
		self._testFilterAndAttributes(AuditSoftwareOnClient, attributes, **filter)
		return []

	def auditSoftwareOnClient_deleteObjects(self, auditSoftwareOnClients: list[AuditSoftwareOnClient]) -> None:
		pass

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   AuditHardwares                                                                            -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def _checkHardwareClass(self, auditHardwareOrauditHardwareOnHost: AuditHardware | AuditHardwareOnHost) -> None:
		hardwareClass = auditHardwareOrauditHardwareOnHost.getHardwareClass()
		if not AuditHardware.hardware_attributes.get(hardwareClass):
			raise ValueError(f"Attributes for hardware class '{hardwareClass}' not found, please check hwaudit.conf")

	def auditHardware_insertObject(self, auditHardware: AuditHardware) -> None:
		auditHardware = to_object_class(auditHardware, AuditHardware)
		auditHardware.setDefaults()
		self._checkHardwareClass(auditHardware)

	def auditHardware_updateObject(self, auditHardware: AuditHardware) -> None:
		auditHardware = to_object_class(auditHardware, AuditHardware)
		self._checkHardwareClass(auditHardware)

	def auditHardware_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.auditHardware_getObjects(attributes, **filter)]

	def auditHardware_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[AuditHardware]:
		return []

	def auditHardware_deleteObjects(self, auditHardwares: list[AuditHardware]) -> None:
		pass

	def auditHardware_getConfig(self, language: str | None = None) -> list[dict[str, Any]]:
		"""
		Get the audit hardware configuration from the (json) configuration file.
		"""
		if not self._auditHardwareConfigFile or not os.path.exists(self._auditHardwareConfigFile):
			logger.info("Audit hardware configuration file '%s' does not exist", self._auditHardwareConfigFile)
			return []
		try:
			with open(self._auditHardwareConfigFile, "r", encoding="utf-8") as file:
				return json.load(file)
		except Exception as err:
			logger.error("Failed to read audit hardware configuration from file '%s': %s", self._auditHardwareConfigFile, err)
			return []

	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	# -   AuditHardwareOnHosts                                                                      -
	# - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -
	def auditHardwareOnHost_insertObject(self, auditHardwareOnHost: AuditHardwareOnHost) -> None:
		auditHardwareOnHost = to_object_class(auditHardwareOnHost, AuditHardwareOnHost)
		auditHardwareOnHost.setDefaults()
		self._checkHardwareClass(auditHardwareOnHost)
		self._context.auditHardware_insertObject(AuditHardware.fromHash(auditHardwareOnHost.toHash()))

	def auditHardwareOnHost_updateObject(self, auditHardwareOnHost: AuditHardwareOnHost) -> None:
		auditHardwareOnHost = to_object_class(auditHardwareOnHost, AuditHardwareOnHost)
		self._checkHardwareClass(auditHardwareOnHost)

	def auditHardwareOnHost_getHashes(self, attributes: list[str] | None = None, **filter: Any) -> list[dict[str, Any]]:
		return [obj.toHash() for obj in self.auditHardwareOnHost_getObjects(attributes, **filter)]

	def auditHardwareOnHost_getObjects(self, attributes: list[str] | None = None, **filter: Any) -> list[AuditHardwareOnHost]:
		return []

	def auditHardwareOnHost_deleteObjects(self, auditHardwareOnHosts: list[AuditHardwareOnHost]) -> None:
		pass


class ModificationTrackingBackend:
	"""
	Mixin for backends which execute method calls on ``self._backend`` and
	inform the registered listeners about modifications.
	"""

	def __init__(self) -> None:
		self._backend: Any = None
		self._backendChangeListeners: list[BackendModificationListener] = []

	def addBackendChangeListener(self, backendChangeListener: BackendModificationListener) -> None:
		if backendChangeListener in self._backendChangeListeners:
			return
		self._backendChangeListeners.append(backendChangeListener)

	def removeBackendChangeListener(self, backendChangeListener: BackendModificationListener) -> None:
		if backendChangeListener not in self._backendChangeListeners:
			return
		self._backendChangeListeners.remove(backendChangeListener)

	def _fireEvent(self, event: str, *args: Any) -> None:
		for bcl in self._backendChangeListeners:
			try:
				meth = getattr(bcl, event)
				meth(self, *args)
			except Exception as err:
				logger.error(err)

	def _executeMethod(self, methodName: str, **kwargs: Any) -> Any:
		logger.debug("ModificationTrackingBackend %s: executing %s on backend %s", self, methodName, self._backend)
		meth = getattr(self._backend, methodName)
		result = meth(**kwargs)
		action = methodName.split("_", 1)[1] if "_" in methodName else None

		if action in ("insertObject", "updateObject", "deleteObjects"):
			value = next(iter(kwargs.values()))
			if action == "insertObject":
				self._fireEvent("objectInserted", value)
			elif action == "updateObject":
				self._fireEvent("objectUpdated", value)
			else:
				self._fireEvent("objectsDeleted", value)
			self._fireEvent("backendModified")

		return result
