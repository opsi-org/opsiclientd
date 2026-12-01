# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

"""
Thin wrapper around sqlite3.

Provides sessions (connections) and small helpers to run queries.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Generator
from contextlib import contextmanager
from typing import Any

from opsi.exception import BackendBadValueError
from opsi.logging import get_logger

__all__ = ("SQLite",)

logger = get_logger()

MEMORY_DATABASE = ":memory:"


def only_allow_select(query: str) -> None:
	if not query.strip().lower().startswith(("select", "pragma")):
		raise ValueError("Only queries to SELECT/PRAGMA data are allowed.")


class SQLite:
	"""
	Handles basic SQLite functionality.

	Queries are passed as strings, values are escaped with the escape* methods.
	Sessions are re-entrant per thread: a nested session shares the connection
	of the outermost one, which commits or rolls back.

	With ignore_unknown_columns, insert and update skip values for which the table has no column.
	The skipped columns are collected in ignored_columns as (table, column).
	"""

	AUTOINCREMENT = ""

	def __init__(
		self, database: str = MEMORY_DATABASE, log_queries: bool = False, ignore_unknown_columns: bool = False, **_kwargs: Any
	) -> None:
		self._database = str(database)
		self.log_queries = log_queries
		self.ignore_unknown_columns = ignore_unknown_columns
		self.ignored_columns: set[tuple[str, str]] = set()
		self._tables: dict[str, list[str]] = {}
		# Schema version and the columns of all tables at this version
		self._columns: tuple[int, dict[str, set[str]]] = (-1, {})
		self._local = threading.local()
		self._memory_connection: sqlite3.Connection | None = None
		self._memory_lock = threading.RLock()

		try:
			self.init_connection()
		except Exception as err:
			logger.error("Problem connecting to SQLite database '%s': %s, recreating", self._database, err)
			self.delete_db()
			self.init_connection()

	def __repr__(self) -> str:
		return f"<{self.__class__.__name__}(database={self._database})>"

	def init_connection(self) -> None:
		logger.info("Connecting to SQLite database '%s'", self._database)
		with self.session() as session:
			self.getTables(session)

	def disconnect(self) -> None:
		if self._memory_connection:
			self._memory_connection.close()
			self._memory_connection = None
			self._columns = (-1, {})

	def delete_db(self) -> None:
		self.disconnect()
		self._tables = {}
		# The schema version of a new database starts from the beginning
		self._columns = (-1, {})
		if self._database != MEMORY_DATABASE and os.path.exists(self._database):
			os.remove(self._database)

	def _connect(self) -> sqlite3.Connection:
		if self._database == MEMORY_DATABASE:
			if not self._memory_connection:
				self._memory_connection = sqlite3.connect(self._database, check_same_thread=False)
				self._memory_connection.row_factory = sqlite3.Row
			return self._memory_connection
		connection = sqlite3.connect(self._database, timeout=30)
		connection.row_factory = sqlite3.Row
		return connection

	@contextmanager
	def session(self, commit: bool = True) -> Generator[sqlite3.Connection]:
		connection: sqlite3.Connection | None = getattr(self._local, "connection", None)
		if connection:
			# Nested session, the outermost session takes care of the transaction
			yield connection
			return

		is_memory = self._database == MEMORY_DATABASE
		if is_memory:
			self._memory_lock.acquire()
		connection = self._connect()
		self._local.connection = connection
		try:
			yield connection
			if commit:
				connection.commit()
		except BaseException:
			connection.rollback()
			raise
		finally:
			self._local.connection = None
			if is_memory:
				self._memory_lock.release()
			else:
				connection.close()

	def execute(self, session: sqlite3.Connection, query: str) -> None:
		session.execute(query)

	def getSet(self, session: sqlite3.Connection, query: str) -> list[dict[str, Any]]:
		"""
		Return a list of rows, every row is a dict of key / values pairs.
		"""
		logger.trace("getSet: %s", query)
		only_allow_select(query)
		return [dict(row) for row in session.execute(query).fetchall()]

	def getRows(self, session: sqlite3.Connection, query: str) -> list[list[Any]]:
		"""
		Return a list of rows, every row is a list of values.
		"""
		logger.trace("getRows: %s", query)
		only_allow_select(query)
		return [list(row) for row in session.execute(query).fetchall()]

	def getRow(self, session: sqlite3.Connection, query: str) -> list[Any]:
		"""
		Return one row as value list.
		"""
		logger.trace("getRow: %s", query)
		only_allow_select(query)
		row = session.execute(query).fetchone()
		return list(row) if row else []

	def getColumns(self, session: sqlite3.Connection, table: str) -> set[str] | None:
		"""
		Get the lowercased column names of a table, None if the table does not exist.

		The result is cached until the schema of the database changes.
		"""
		# Read the version first: if the schema changes in between, the next call reloads
		schema_version = session.execute("PRAGMA schema_version;").fetchone()[0]
		cached_version, columns = self._columns
		if cached_version != schema_version:
			columns = {name: {column.lower() for column in table_columns} for name, table_columns in self.getTables(session).items()}
			self._columns = (schema_version, columns)
		return columns.get(table.upper())

	def _known_columns_only(self, session: sqlite3.Connection, table: str, valueHash: dict[str, Any]) -> dict[str, Any]:
		if not self.ignore_unknown_columns:
			return valueHash
		columns = self.getColumns(session, table)
		if columns is None:
			return valueHash

		# Column names are case-insensitive in SQLite
		known_values = {key: value for key, value in valueHash.items() if key.lower() in columns}
		for column in valueHash.keys() - known_values.keys():
			if (table, column) not in self.ignored_columns:
				self.ignored_columns.add((table, column))
				logger.warning("Table '%s' of %s has no column '%s', value will not be stored", table, self, column)
		return known_values

	def insert(self, session: sqlite3.Connection, table: str, valueHash: dict[str, Any]) -> int:
		valueHash = self._known_columns_only(session, table, valueHash)
		if not valueHash:
			raise BackendBadValueError("No values given")

		col_names = ",".join(f"`{col_name}`" for col_name in valueHash)
		bind_names = ",".join(f":{col_name}" for col_name in valueHash)
		query = f"INSERT INTO `{table}` ({col_names}) VALUES ({bind_names})"
		logger.trace("insert: %s - %s", query, valueHash)
		return session.execute(query, valueHash).lastrowid or 0

	def update(
		self,
		session: sqlite3.Connection,
		table: str,
		where: str,
		valueHash: dict[str, Any],
		updateWhereNone: bool = False,
	) -> int:
		valueHash = self._known_columns_only(session, table, valueHash)
		if not valueHash:
			raise BackendBadValueError("No values given")

		updates = [f"`{key}` = :{key}" for key, value in valueHash.items() if value is not None or updateWhereNone]
		query = f"UPDATE `{table}` SET {','.join(updates)} WHERE {where}"
		logger.trace("update: %s - %s", query, valueHash)
		return session.execute(query, valueHash).rowcount

	def delete(self, session: sqlite3.Connection, table: str, where: str) -> int:
		query = f"DELETE FROM `{table}` WHERE {where}"
		logger.trace("delete: %s", query)
		return session.execute(query).rowcount

	def getTables(self, session: sqlite3.Connection | None = None, allow_cached: bool = False) -> dict[str, list[str]]:
		"""
		Get what tables are present in the database.

		Table names will always be uppercased.

		:returns: A dict with the table name as key and the field names as value.
		"""
		if self._tables and allow_cached:
			return self._tables
		if not session:
			raise RuntimeError("Session required to get tables, if allow_cached is False")
		self._tables = {}
		for row in self.getSet(session, "SELECT name FROM sqlite_master WHERE type = 'table';"):
			table_name = row["name"].upper()
			self._tables[table_name] = [col["name"] for col in self.getSet(session, f"PRAGMA table_info(`{table_name}`);")]
			logger.trace("Fields in %s: %s", table_name, self._tables[table_name])
		return self._tables

	def getTableCreationOptions(self, table: str) -> str:
		return ""

	@staticmethod
	def escape(string: str) -> str:
		"""
		Escape a string to be used inside a single quoted SQL string literal.
		"""
		return string.replace("'", "''")
