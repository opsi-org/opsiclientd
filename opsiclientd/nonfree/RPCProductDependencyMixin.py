# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.

"""
RPCProductDependencyMixin

copied from opsiconfd.backend.rpc.obj_product_dependency
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from typing import Protocol

from opsi.exception import OpsiError
from opsi.logging import TRACE, get_logger
from opsi.opsi.service.model.object import (
	Product,
	ProductDependency,
	ProductOnClient,
	ProductOnDepot,
)

logger = get_logger()


class OpsiProductNotAvailableError(OpsiError):
	ExceptionShortDescription = "Product not available on depot"


class OpsiProductNotAvailableOnDepotError(OpsiError):
	ExceptionShortDescription = "Product not available on depot"


@dataclass
class ProductActionGroup:
	priority: int = 0
	product_on_clients: list[ProductOnClient] = field(default_factory=list)
	priorities: dict[str, int] = field(default_factory=dict)
	dependencies: dict[str, list[ProductDependency]] = field(default_factory=lambda: defaultdict(list))
	sort_log: list[str] = field(default_factory=list)

	def log(self, level: int = TRACE) -> None:
		if not logger.isEnabledFor(level):
			return
		logger.log(level, "=> Product action group (prio %r)", self.priority)
		for product_on_clients in self.product_on_clients:
			logger.log(level, "   -> %s: %s", product_on_clients.productId, product_on_clients.actionRequest)


@dataclass
class ActionGroup:
	priority: int = 0
	actions: list[Action] = field(default_factory=list)
	dependencies: dict[str, list[ProductDependency]] = field(default_factory=dict)
	sort_log: list[str] = field(default_factory=list)

	def sort(self, ordering: dict[str, list[tuple[str, str]]]) -> None:
		logger.debug("Sort actions by priority and productId")
		self.actions.sort(key=lambda a: (a.priority * -1, a.product_id))
		prods = [f"{a.product_id}({a.priority})" for a in self.actions]
		log = f"Ordered by priority and productId: {','.join(prods)}"
		logger.debug(log)
		self.sort_log.append(log)

		run_number = 0
		while run_number < len(self.actions):
			logger.debug("Dependency sort run #%d", run_number)
			run_number += 1
			actions = self.actions.copy()
			for action in actions:
				for required_id, requirement_type in ordering.get(action.product_id, []):
					pos_prd = -1
					pos_req = -1
					for idx, act in enumerate(self.actions):
						if act.product_id == action.product_id:
							pos_prd = idx
						elif act.product_id == required_id:
							pos_req = idx
						if pos_prd > -1 and pos_req > -1:
							break

					if pos_req == -1:
						continue
					if requirement_type == "before":
						if pos_req > pos_prd:
							log = f"Sort run #{run_number}: Moving {required_id!r} ({pos_req}) before {action.product_id!r} ({pos_prd})"
							logger.debug(log)
							self.sort_log.append(log)
							self.actions.insert(pos_prd, self.actions.pop(pos_req))
					elif requirement_type == "after" and pos_req < pos_prd:
						log = f"Sort run #{run_number}: Moving {required_id!r} ({pos_req}) after {action.product_id!r} ({pos_prd})"
						logger.debug(log)
						self.sort_log.append(log)
						# Do not insert at pos_prd + 1, because pos_req < pos_prd and pop(pos_req)!
						self.actions.insert(pos_prd, self.actions.pop(pos_req))
			if actions == self.actions:
				logger.debug("Sort run finished after %d iterations", run_number)
				break

	def add_action(self, action: Action) -> None:
		self.actions.append(action)
		max_priority = max(self.priority, action.priority)
		min_priority = min(self.priority, action.priority)
		if max_priority > 0:
			# Prefer highest priority > 0
			self.priority = max_priority
		elif min_priority < 0:
			# After that prefer lowest priority < 0
			self.priority = min_priority


@dataclass
class Action:
	product_id: str
	product_type: str
	action: str
	priority: int = 0
	product_on_client: ProductOnClient | None = None

	def __post_init__(self) -> None:
		if self.action == "uninstall":
			self.priority = -self.priority

	def get_product_on_client(self, client_id: str) -> ProductOnClient:
		product_on_client = (
			self.product_on_client.clone()
			if self.product_on_client
			else ProductOnClient(productId=self.product_id, productType=self.product_type, clientId=client_id)
		)
		product_on_client.actionRequest = self.action
		return product_on_client


class RPCProductDependencyMixin(Protocol):
	def get_product_action_groups(
		self, product_on_clients: list[ProductOnClient], *, ignore_unavailable_products: bool = True
	) -> dict[str, list[ProductActionGroup]]:
		product_cache: dict[tuple[str, str, str], Product] = {}
		product_on_depot_cache: dict[tuple[str, str], ProductOnDepot] = {}
		product_on_client_cache: dict[tuple[str, str], ProductOnClient] = {}
		product_dependency_cache: dict[tuple[str, str, str], list[ProductDependency]] = {}
		product_on_clients_by_client_id: dict[str, list[ProductOnClient]] = defaultdict(list)
		product_ids = set()
		for poc in product_on_clients:
			product_on_clients_by_client_id[poc.clientId].append(poc)
			product_ids.add(poc.productId)
		client_ids = list(product_on_clients_by_client_id)
		client_to_depot = {c2d["clientId"]: c2d["depotId"] for c2d in self.configState_getClientToDepotserver(clientIds=client_ids)}  # ty: ignore[missing-attribute]
		depot_ids = list(set(client_to_depot.values()))
		product_action_groups: dict[str, list[ProductActionGroup]] = {c: [] for c in client_ids}

		if product_ids:
			# Prefill caches
			for dependency in self.productDependency_getObjects(productId=list(product_ids)):  # ty: ignore[missing-attribute]
				pdkey = (dependency.productId, dependency.productVersion, dependency.packageVersion)
				if pdkey not in product_dependency_cache:
					product_dependency_cache[pdkey] = []
				product_dependency_cache[pdkey].append(dependency)
				product_ids.add(dependency.requiredProductId)

			for product in self.product_getObjects(id=list(product_ids)):  # ty: ignore[missing-attribute]
				pkey = (product.id, product.productVersion, product.packageVersion)
				product_cache[pkey] = product

			if depot_ids:
				for product_on_depot in self.productOnDepot_getObjects(productId=list(product_ids), depotId=depot_ids):  # ty: ignore[missing-attribute]
					podkey = (product_on_depot.depotId, product_on_depot.productId)
					product_on_depot_cache[podkey] = product_on_depot

		def get_product(product_id: str, product_version: str, package_version: str) -> Product:
			pkey = (product_id, product_version, package_version)
			if pkey not in product_cache:
				objs = self.product_getObjects(  # ty: ignore[missing-attribute]
					id=product_id,
					productVersion=product_version,
					packageVersion=package_version,
				)
				if not objs:
					raise OpsiProductNotAvailableError(f"Product {product_id!r} (version: {product_version}-{package_version}) not found")
				product_cache[pkey] = objs[0]

			return product_cache[pkey]

		def get_product_on_depot(
			depot_id: str, product_id: str, product_version: str | None = None, package_version: str | None = None
		) -> ProductOnDepot:
			pkey = (depot_id, product_id)
			if pkey not in product_on_depot_cache:
				objs = self.productOnDepot_getObjects(productId=product_id, depotId=depot_id)  # ty: ignore[missing-attribute]
				if not objs:
					raise OpsiProductNotAvailableOnDepotError(
						f"Product {product_id!r} (version: {product_version}-{package_version}) not found on depot {depot_id}"
					)
				product_on_depot_cache[pkey] = objs[0]

			if (product_version and product_on_depot_cache[pkey].productVersion != product_version) or (
				package_version and product_on_depot_cache[pkey].packageVersion != package_version
			):
				raise OpsiProductNotAvailableOnDepotError(
					f"Product {product_id!r} (version: {product_version}-{package_version}) not found on depot {depot_id}"
				)

			return product_on_depot_cache[pkey]

		def get_product_dependencies(product_id: str, product_version: str, package_version: str) -> list[ProductDependency]:
			pkey = (product_id, product_version, package_version)
			if pkey not in product_dependency_cache:
				objs = self.productDependency_getObjects(  # ty: ignore[missing-attribute]
					productId=product_id, productVersion=product_version, packageVersion=package_version
				)
				product_dependency_cache[pkey] = objs
			return product_dependency_cache[pkey]

		def get_product_on_client(product_id: str, product_type: str, client_id: str) -> ProductOnClient:
			pkey = (client_id, product_id)
			if pkey not in product_on_client_cache:
				for poc in product_on_clients_by_client_id.get(client_id, []):
					if poc.productId == product_id:
						product_on_client_cache[pkey] = poc
						break
			if pkey not in product_on_client_cache:
				objs = self.productOnClient_getObjects(productId=product_id, clientId=client_id)  # ty: ignore[missing-attribute]
				if not objs:
					poc = ProductOnClient(productId=product_id, productType=product_type, clientId=client_id)
					poc.setDefaults()
					objs = [poc]
				product_on_client_cache[pkey] = objs[0]
			return product_on_client_cache[pkey]

		@dataclass
		class ActionSorter:
			client_id: str
			depot_id: str
			groups: list[ActionGroup] = field(default_factory=list)
			unsorted_actions: dict[str, list[Action]] = field(default_factory=lambda: defaultdict(list))
			product_id_groups: list[set[str]] = field(default_factory=list)
			dependencies: dict[str, list[ProductDependency]] = field(default_factory=lambda: defaultdict(list))
			ordering: dict[str, list[tuple[str, str]]] = field(default_factory=lambda: defaultdict(list))
			uninstall_variants: dict[str, str] = field(default_factory=dict)

			def process_dependencies(
				self,
				action: Action,
				dependency_path: list[str] | None = None,
			) -> None:
				dependency_path = dependency_path or []
				dependency_path.append(action.product_id)
				try:
					product_on_depot = get_product_on_depot(depot_id=self.depot_id, product_id=action.product_id)
					product = get_product(
						product_id=action.product_id,
						product_version=product_on_depot.productVersion,
						package_version=product_on_depot.packageVersion,
					)
				except (OpsiProductNotAvailableError, OpsiProductNotAvailableOnDepotError) as err:
					if not ignore_unavailable_products:
						raise
					logger.info(err)
					return

				for dependency in get_product_dependencies(
					product_id=product.id,
					product_version=product.productVersion,
					package_version=product.packageVersion,
				):
					if dependency.productAction != action.action:
						continue

					logger.debug("Dependency found: %r", dependency)
					required_id = dependency.requiredProductId
					needs_installed = (
						not dependency.requiredAction
						and dependency.requiredInstallationStatus == "installed"
						and dependency.requirementType == "before"
					)
					if needs_installed and required_id in self.uninstall_variants:
						base = get_product_on_client(required_id, action.product_type, self.client_id)
						variant_id = self.uninstall_variants[required_id]
						variant = product_on_depot_cache[(self.depot_id, variant_id)]
						if (
							base.actionRequest in (None, "none")
							and dependency.requiredProductVersion in (None, "", variant.productVersion)
							and dependency.requiredPackageVersion in (None, "", variant.packageVersion)
						):
							required_id = variant_id
					if required_id in dependency_path:
						continue
					try:
						dep_product_on_depot = get_product_on_depot(
							depot_id=self.depot_id,
							product_id=required_id,
							product_version=dependency.requiredProductVersion,
							package_version=dependency.requiredPackageVersion,
						)
						dep_product = get_product(
							product_id=required_id,
							product_version=dep_product_on_depot.productVersion,
							package_version=dep_product_on_depot.packageVersion,
						)
					except (OpsiProductNotAvailableError, OpsiProductNotAvailableOnDepotError) as err:
						if not ignore_unavailable_products:
							raise
						logger.info(err)
						continue

					dep_poc = get_product_on_client(product_id=dep_product.id, product_type=dep_product.getType(), client_id=client_id)
					fulfilled = (
						not dependency.requiredAction
						and dependency.requiredInstallationStatus == dep_poc.installationStatus
						and (not dep_poc.productVersion or dependency.requiredProductVersion in (None, "", dep_poc.productVersion))
						and (not dep_poc.packageVersion or dependency.requiredPackageVersion in (None, "", dep_poc.packageVersion))
					)

					if dependency.requirementType and dependency not in self.dependencies[product.id]:
						# Only "hard" requirements should affect action order
						self.dependencies[product.id].append(dependency)
						requirement_type = dependency.requirementType
						if needs_installed and fulfilled and dep_poc.actionRequest == "uninstall":
							# Keep the prerequisite installed until the dependent action has finished.
							requirement_type = "after"
						self.ordering[product.id].append((required_id, requirement_type))
						group_idx = set()
						for product_id in action.product_id, dep_product.id:
							for idx, product_group in enumerate(self.product_id_groups):
								if product_id in product_group:
									group_idx.add(idx)
									break
						if not group_idx:
							self.product_id_groups.append({action.product_id, dep_product.id})
						else:
							gidx = sorted(group_idx)
							if len(gidx) > 1:
								self.product_id_groups[gidx[0]].update(self.product_id_groups[gidx[1]])
								del self.product_id_groups[gidx[1]]
							self.product_id_groups[gidx[0]].add(action.product_id)
							self.product_id_groups[gidx[0]].add(dep_product.id)

					if fulfilled:
						continue
					required_action = dependency.requiredAction
					if not required_action:
						if dependency.requiredInstallationStatus == "installed":
							required_action = "setup"
						elif dependency.requiredInstallationStatus == "not_installed":
							required_action = "uninstall"
						else:
							raise ValueError(f"Invalid requiredInstallationStatus: '{dependency.requiredInstallationStatus}'")

					assert required_action

					if not getattr(dep_product, f"{required_action}Script"):
						logger.warning(
							"%r cannot be fulfilled because product %r is missing a %sScript", dependency, dep_product, required_action
						)
						continue

					dep_action = Action(
						product_id=dep_product.id,
						product_type=dep_product.getType(),
						action=required_action,
						priority=dep_product.priority or 0,
					)
					self.unsorted_actions[dep_action.product_id].append(dep_action)

					self.process_dependencies(
						action=dep_action,
						dependency_path=dependency_path,
					)

			def process_product_on_clients(self, product_on_clients: list[ProductOnClient]) -> None:
				logger.debug("Add ProductOnClients to unsorted actions")
				for poc in product_on_clients:
					self.add_product_on_client(poc)
				for poc in sorted(product_on_clients, key=lambda poc: poc.productId):
					base_id, separator, _ = poc.productId.partition("--")
					if (
						separator
						and poc.productId in self.unsorted_actions
						and poc.actionRequest == "uninstall"
						and poc.installationStatus == "installed"
					):
						self.uninstall_variants.setdefault(base_id, poc.productId)

				logger.debug("Add dependent actions to unsorted actions")
				for actions in list(self.unsorted_actions.values()):
					for action in actions:
						self.process_dependencies(action)

				logger.trace("Dependencies: %r", self.dependencies)
				logger.debug("Product ID groups: %r", self.product_id_groups)

				logger.debug("Merge duplicate actions")
				for product_id, actions in self.unsorted_actions.items():
					if len(actions) <= 1:
						continue
					action = actions[0]
					product_on_client = None
					for act in actions:
						if not product_on_client and act.product_on_client:
							product_on_client = act.product_on_client
						if not act.action or act.action == "none":
							continue
						action = act
					action.product_on_client = product_on_client
					self.unsorted_actions[product_id] = [action]

				logger.debug("Build and sort action groups")
				for product_id_group in self.product_id_groups:
					group = ActionGroup()
					for product_id in product_id_group:
						actions = self.unsorted_actions.pop(product_id, [])
						if actions:
							group.add_action(actions[0])
							dependencies = self.dependencies.get(actions[0].product_id)
							if dependencies:
								group.dependencies[actions[0].product_id] = dependencies
					group.sort(self.ordering)
					self.groups.append(group)

				logger.debug("Add remaining independent actions")
				for product_id, actions in self.unsorted_actions.items():
					group = ActionGroup()
					group.add_action(actions[0])
					self.groups.append(group)

				logger.debug("Sort action groups by priority")
				self.groups.sort(key=lambda g: g.priority, reverse=True)

			def add_product_on_client(self, product_on_client: ProductOnClient) -> None:
				try:
					product_on_depot = get_product_on_depot(depot_id=self.depot_id, product_id=product_on_client.productId)
					product = get_product(
						product_id=product_on_client.productId,
						product_version=product_on_depot.productVersion,
						package_version=product_on_depot.packageVersion,
					)
				except (OpsiProductNotAvailableError, OpsiProductNotAvailableOnDepotError) as err:
					if not ignore_unavailable_products:
						raise
					logger.info(err)
					return

				action = Action(
					product_id=product_on_client.productId,
					product_type=product_on_client.productType,
					action=product_on_client.actionRequest or "none",
					priority=product.priority or 0,
					product_on_client=product_on_client,
				)
				self.unsorted_actions[action.product_id].append(action)

		for client_id, pocs in product_on_clients_by_client_id.items():
			product_action_groups[client_id] = []
			depot_id = client_to_depot.get(client_id, client_id)

			action_sorter = ActionSorter(client_id=client_id, depot_id=depot_id)
			action_sorter.process_product_on_clients(pocs)

			# Build ProductActionGroups and add action_sequence to ProductOnClient objects
			action_sequence = 0
			for a_group in action_sorter.groups:
				group = ProductActionGroup(priority=a_group.priority, dependencies=a_group.dependencies, sort_log=a_group.sort_log)
				for action in a_group.actions:
					group.priorities[action.product_id] = action.priority
					poc = action.get_product_on_client(client_id)
					if action.action and action.action != "none":
						poc.actionSequence = action_sequence
						action_sequence += 1
					else:
						poc.actionSequence = -1
					group.product_on_clients.append(poc)
				product_action_groups[client_id].append(group)
				group.log()

		return product_action_groups
