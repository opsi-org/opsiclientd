# opsiclientd is part of the desktop management solution opsi http://www.opsi.org
# Copyright (c) 2010-2026 uib GmbH <info@uib.de>
# This code is owned by the uib GmbH, Mainz, Germany (uib.de). All rights reserved.
# License: AGPL-3.0-only

from types import SimpleNamespace

import pytest

from opsiclientd.nonfree import speed_limiter
from opsiclientd.nonfree.speed_limiter import NetworkUsageMonitor, SpeedLimiter


class FakeClock:
	def __init__(self) -> None:
		self.now = 1000.0
		self.sleeps: list[float] = []

	def time(self) -> float:
		return self.now

	def sleep(self, seconds: float) -> None:
		self.sleeps.append(seconds)
		self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> FakeClock:
	fake_clock = FakeClock()
	monkeypatch.setattr(speed_limiter, "time", SimpleNamespace(time=fake_clock.time, monotonic=fake_clock.time, sleep=fake_clock.sleep))
	return fake_clock


def transfer(limiter: SpeedLimiter, clock: FakeClock, chunk_size: int, chunk_seconds: float, chunks: int) -> None:
	for _ in range(chunks):
		clock.now += chunk_seconds
		limiter.limit(chunk_size)


def test_no_limit(clock: FakeClock) -> None:
	limiter = SpeedLimiter()
	assert limiter.limit(1000) == 256 * 1024
	assert not clock.sleeps


def test_max_bandwidth_slows_down_fast_transfer(clock: FakeClock) -> None:
	limiter = SpeedLimiter()
	limiter.set_bandwidth(max_bandwidth=100_000)
	# 3.2 MB/s
	transfer(limiter, clock, 32_000, 0.01, 50)
	assert clock.sleeps
	assert all(seconds > 0 for seconds in clock.sleeps)
	assert clock.sleeps[-1] > clock.sleeps[0]
	assert limiter.limit(32_000) <= 256 * 1024


def test_max_bandwidth_speeds_up_slow_transfer(clock: FakeClock) -> None:
	limiter = SpeedLimiter()
	limiter.set_bandwidth(max_bandwidth=1_000_000)
	# 32 kB/s, far below the limit
	transfer(limiter, clock, 32_000, 1.0, 20)
	assert max(clock.sleeps) < 0.001


@pytest.mark.parametrize(
	("total_usage", "max_bandwidth", "expected_limit"),
	[
		# Other applications use most of the network: limit to 20% of the total traffic
		(10_000_000, 0, 2_000_000),
		# Dynamic limit would be above the maximum bandwidth, which is used instead
		(10_000_000, 1_000_000, 0),
		# Nearly all traffic is ours
		(320_000, 0, 0),
		# Unknown network usage
		(0, 0, 0),
	],
)
def test_dynamic_limit(clock: FakeClock, total_usage: float, max_bandwidth: int, expected_limit: float) -> None:
	limiter = SpeedLimiter(network_usage=lambda: total_usage)
	limiter.set_bandwidth(max_bandwidth=max_bandwidth, dynamic=True)
	# 320 kB/s
	transfer(limiter, clock, 32_000, 0.1, 30)
	assert limiter._dynamic_limit == expected_limit


def test_dynamic_limit_not_applied_to_slow_transfer(clock: FakeClock) -> None:
	limiter = SpeedLimiter(network_usage=lambda: 10_000_000)
	limiter.set_bandwidth(dynamic=True)
	# 10 kB/s is below the minimum dynamic limit
	transfer(limiter, clock, 10_000, 1.0, 10)
	assert limiter._dynamic_limit == 0


def test_failing_network_usage_disables_dynamic_limit(clock: FakeClock) -> None:
	def network_usage() -> float:
		raise RuntimeError("no counters")

	limiter = SpeedLimiter(network_usage=network_usage)
	limiter.set_bandwidth(dynamic=True)
	transfer(limiter, clock, 32_000, 0.1, 30)
	assert limiter._dynamic is False
	assert limiter.limit(32_000) == 256 * 1024


def test_network_usage_monitor(monkeypatch: pytest.MonkeyPatch, clock: FakeClock) -> None:
	received = {"lo": 1_000_000, "eth0": 5_000, "wlan0": 1_000}
	addresses = {
		"lo": [SimpleNamespace(address="127.0.0.1")],
		"eth0": [SimpleNamespace(address="aa:bb:cc:dd:ee:ff"), SimpleNamespace(address="192.168.1.2")],
		"wlan0": [SimpleNamespace(address="fe80::1%wlan0")],
	}
	monkeypatch.setattr(speed_limiter.psutil, "net_if_addrs", lambda: addresses)
	monkeypatch.setattr(
		speed_limiter.psutil,
		"net_io_counters",
		lambda pernic: {name: SimpleNamespace(bytes_recv=value) for name, value in received.items()},
	)

	monitor = NetworkUsageMonitor()
	assert monitor.bytes_per_second() == 0
	received.update({"lo": 9_000_000, "eth0": 15_000, "wlan0": 6_000})
	clock.now += 0.5
	# Not enough time passed for a new measurement
	assert monitor.bytes_per_second() == 0
	clock.now += 1.5
	# Loopback traffic is ignored
	assert monitor.bytes_per_second() == pytest.approx(15_000 / 2)
	clock.now += 0.2
	assert monitor.bytes_per_second() == pytest.approx(15_000 / 2)
