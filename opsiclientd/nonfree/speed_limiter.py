# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.

"""
Limit the speed of downloads.
"""

from __future__ import annotations

import ipaddress
import statistics
import time
from typing import TYPE_CHECKING, Any

import psutil
from opsi.logging import get_logger

if TYPE_CHECKING:
	from collections.abc import Callable

logger = get_logger()


class NetworkUsageMonitor:
	"""
	Measures the traffic received by this machine.

	The traffic of all non-loopback interfaces is taken into account,
	including the traffic of other applications.
	"""

	_min_sample_interval = 1.0

	def __init__(self) -> None:
		self._last_time: float | None = None
		self._last_bytes = 0
		self._bytes_per_second = 0.0

	@staticmethod
	def _is_loopback(addresses: list[Any]) -> bool:
		for address in addresses:
			try:
				if ipaddress.ip_address(address.address.split("%")[0]).is_loopback:
					return True
			except ValueError:
				continue
		return False

	def _bytes_received(self) -> int:
		loopback = {name for name, addresses in psutil.net_if_addrs().items() if self._is_loopback(addresses)}
		return sum(counters.bytes_recv for name, counters in psutil.net_io_counters(pernic=True).items() if name not in loopback)

	def bytes_per_second(self) -> float:
		"""
		Received bytes per second, measured over at least one second.
		"""
		now = time.monotonic()
		if self._last_time is None:
			self._last_time = now
			self._last_bytes = self._bytes_received()
			return 0.0

		elapsed = now - self._last_time
		if elapsed >= self._min_sample_interval:
			received = self._bytes_received()
			self._bytes_per_second = max(received - self._last_bytes, 0) / elapsed
			self._last_time = now
			self._last_bytes = received
		return self._bytes_per_second


class SpeedLimiter:
	"""
	Limits the speed of a download by sleeping between the chunks and adjusting the chunk size.

	The maximum bandwidth is a fixed limit in bytes per second.
	With the dynamic limit the bandwidth is reduced if other applications are using the network.
	If both are set, the maximum bandwidth is an upper limit for the dynamic limit.
	"""

	# Average share of our traffic at or below which other traffic is assumed
	_dynamic_threshold_limit = 0.75
	# Average share of our traffic at or above which no other traffic is assumed
	_dynamic_threshold_no_limit = 0.95
	# Share of the total traffic we are allowed to use if other traffic is detected
	_dynamic_limit_rate = 0.2
	_min_dynamic_limit = 20_000
	_history_seconds = 5
	_min_history_seconds = 2

	def __init__(
		self,
		min_buffer_size: int = 16,
		max_buffer_size: int = 256 * 1024,
		network_usage: Callable[[], float] | None = None,
	) -> None:
		"""
		`network_usage` returns the currently received bytes per second of the machine.
		"""
		self._min_buffer_size = min_buffer_size
		self._max_buffer_size = max_buffer_size
		self._network_usage = network_usage
		self._dynamic = False
		self._max_bandwidth = 0

		self._speed_data: list[tuple[float, int]] = []
		self._current_speed = 0.0
		self._average_speed = 0.0
		self._usage_data: list[tuple[float, float, float]] = []
		self._dynamic_limit = 0.0
		self._sleep_time = 0.0

	def set_bandwidth(self, max_bandwidth: int = 0, dynamic: bool = False) -> None:
		"""
		Set the limits, `max_bandwidth` is in bytes per second (0 means no fixed limit).
		"""
		logger.info("Setting bandwidth limits to: max=%0.2f kByte/s, dynamic=%s", max_bandwidth / 1000, dynamic)
		self._dynamic = bool(dynamic)
		self._max_bandwidth = max(int(max_bandwidth), 0)

	def _get_network_usage(self) -> float:
		if self._network_usage is None:
			self._network_usage = NetworkUsageMonitor().bytes_per_second
		try:
			return self._network_usage()
		except Exception as err:
			logger.warning("Failed to get network usage, disabling dynamic bandwidth: %s", err)
			self._dynamic = False
			return 0.0

	def _calc_speed(self, num_bytes: int) -> None:
		now = time.time()
		self._speed_data = [(timestamp, count) for timestamp, count in self._speed_data if now - timestamp < self._history_seconds]
		total_bytes = sum(count for _, count in self._speed_data)
		self._speed_data.append((now, num_bytes))

		min_time = self._speed_data[0][0]
		if min_time == now:
			min_time -= 0.5
		self._average_speed = total_bytes / (now - min_time)

		last_time = self._speed_data[-2][0] if len(self._speed_data) > 1 else now - 0.5
		if now != last_time:
			self._current_speed = num_bytes / (now - last_time)

	def _get_dynamic_limit(self) -> float:
		now = time.time()
		if now - self._speed_data[0][0] < self._min_history_seconds:
			# Not enough data to tell our own traffic from the traffic of other applications
			return self._dynamic_limit

		total = self._get_network_usage()
		if total <= 0:
			self._dynamic_limit = 0.0
			return self._dynamic_limit

		# Our part of the total traffic
		usage = min(self._average_speed / total, 1.0)
		self._usage_data = [entry for entry in self._usage_data if now - entry[0] <= self._history_seconds]
		self._usage_data.append((now, total, usage))
		avg_total = statistics.mean(entry[1] for entry in self._usage_data)
		avg_usage = statistics.mean(entry[2] for entry in self._usage_data)
		logger.trace(
			"Average usage: %0.1f%%, average total: %0.2f kByte/s, average speed: %0.2f kByte/s",
			avg_usage * 100,
			avg_total / 1000,
			self._average_speed / 1000,
		)

		if self._average_speed < self._min_dynamic_limit:
			if self._dynamic_limit:
				logger.debug("Not limiting traffic dynamically because average speed is only %0.2f kByte/s", self._average_speed / 1000)
				self._dynamic_limit = 0.0
		elif avg_usage >= self._dynamic_threshold_no_limit:
			if self._dynamic_limit:
				logger.debug("No other traffic detected (average usage %0.1f%%), no dynamic limit", avg_usage * 100)
				self._dynamic_limit = 0.0
		elif avg_usage <= self._dynamic_threshold_limit:
			limit = max(avg_total * self._dynamic_limit_rate, self._min_dynamic_limit)
			if self._max_bandwidth and self._max_bandwidth < limit:
				logger.debug("Not setting dynamic limit, which would be higher than the maximum bandwidth")
			else:
				if limit != self._dynamic_limit:
					logger.debug(
						"Other traffic detected (average usage %0.1f%%, average total %0.2f kByte/s), limiting bandwidth to %0.2f kByte/s",
						avg_usage * 100,
						avg_total / 1000,
						limit / 1000,
					)
				self._dynamic_limit = limit
		return self._dynamic_limit

	def _limit(self, buffer_size: int) -> int:
		bandwidth_limit = float(self._max_bandwidth)
		if self._dynamic:
			bandwidth_limit = self._get_dynamic_limit()
			if self._max_bandwidth and (bandwidth_limit <= 0 or bandwidth_limit > self._max_bandwidth):
				bandwidth_limit = float(self._max_bandwidth)

		if bandwidth_limit <= 0:
			return self._max_buffer_size

		speed = self._current_speed
		if speed > 0:
			if speed > bandwidth_limit:
				factor = speed / bandwidth_limit
				step = 0.00007 if factor < 1.001 else 0.0007 if factor < 1.01 else 0.007
				new_sleep_time = self._sleep_time + step * factor
			else:
				factor = bandwidth_limit / speed
				step = 0.00006 if factor < 1.001 else 0.0006 if factor < 1.01 else 0.006
				new_sleep_time = self._sleep_time - step * factor
			self._sleep_time = max((new_sleep_time + self._sleep_time) / 2, 0.000001)

			if self._sleep_time <= 0.2:
				buffer_size = int(buffer_size * 1.03)
			elif self._sleep_time > 0.3:
				buffer_size = int(buffer_size / 1.1)
				self._sleep_time = 0.3
			buffer_size = min(max(buffer_size, self._min_buffer_size), self._max_buffer_size)
			logger.trace(
				"Transfer speed %0.2f kByte/s, limit: %0.2f kByte/s, sleep time: %0.6f, buffer size: %d",
				speed / 1000,
				bandwidth_limit / 1000,
				self._sleep_time,
				buffer_size,
			)
		else:
			self._sleep_time = 0.000001

		time.sleep(self._sleep_time)
		return buffer_size

	def limit(self, num_bytes_received: int) -> int:
		"""
		To be called after each received chunk, blocks if the transfer is too fast.
		Returns the size of the next chunk.
		"""
		self._calc_speed(num_bytes_received)
		if self._dynamic or self._max_bandwidth:
			return self._limit(buffer_size=num_bytes_received)
		return self._max_buffer_size
