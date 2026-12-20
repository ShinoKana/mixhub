"""System metrics: CPU from tick deltas, nothing invented when a reading fails, the speculative page counted once."""
import os
import subprocess
from unittest import mock

import pytest

from mixhub.hub import metrics
from mixhub.hub.metrics import SystemMetricsMixin as M, cpu_percent_between


def test_cpu_percent_between():
    assert cpu_percent_between((100, 50, 850, 0), (200, 100, 1000, 0)) == 50
    assert cpu_percent_between((0, 0, 0, 0), (10, 0, 0, 90)) == 100  # nice counts as busy
    assert cpu_percent_between((0, 0, 0, 0), (0, 0, 10, 0)) == 0


@pytest.mark.parametrize("prev,cur", [
    (None, (1, 1, 1, 1)),
    ((5, 5, 5, 5), (5, 5, 5, 5)),   # no time passed
    ((9, 5, 5, 5), (8, 9, 9, 9)),   # a counter went back
    ((1, 2, 3), (1, 2, 3, 4)),      # malformed
])
def test_cpu_percent_unknown(prev, cur):
    assert cpu_percent_between(prev, cur) is None


def _darwin(sample):
    return mock.patch.object(metrics, "read_system_sample", return_value=sample)


def test_first_local_sample_has_no_cpu_and_never_asks_load_average():
    M._SYS_METRICS_CACHE.update(cpu_ticks=None, cpu_boot=None, cpu_ts=0.0, data=None)
    s1 = {"cpuTicks": (100, 50, 850, 0), "bootSec": 7, "memoryUsedMiB": 100.0, "memoryTotalMiB": 200.0, "pressure": 1}
    s2 = {**s1, "cpuTicks": (200, 100, 1000, 0)}
    with mock.patch.object(os, "getloadavg", side_effect=AssertionError("load average")):
        with _darwin(s1):
            first = M._darwin_fast_system_metrics()
        with _darwin(s2):
            second = M._darwin_fast_system_metrics()
    assert first["sysCpuPercent"] is None and second["sysCpuPercent"] == 50
    assert second["sysMemoryPercent"] == 50


def test_unreadable_values_stay_unknown_not_defaults():
    M._SYS_METRICS_CACHE.update(cpu_ticks=None, cpu_boot=None, cpu_ts=0.0, data=None)
    with _darwin({"cpuTicks": None, "bootSec": None, "memoryUsedMiB": None, "memoryTotalMiB": None, "pressure": None}):
        r = M._darwin_fast_system_metrics()
    assert r == {"sysCpuPercent": None, "sysMemoryUsedMB": None, "sysMemoryTotalMB": None, "sysMemoryPercent": None,
                 "sysMemoryPressureLevel": None}


def test_vm_stat_fallback_does_not_default_to_16gb_or_normal():
    def boom(*a, **k):
        raise OSError("no")
    with mock.patch.object(metrics.sys, "platform", "darwin"), mock.patch.object(metrics, "read_system_sample", return_value=None), \
            mock.patch.object(metrics.subprocess, "check_output", side_effect=boom):
        r = M.get_system_resource_metrics(force=True)
    assert r["sysCpuPercent"] is None and r["sysMemoryTotalMB"] is None and r["sysMemoryUsedMB"] is None
    assert r["sysMemoryPressureLevel"] is None


@pytest.mark.skipif(os.uname().sysname != "Darwin", reason="Mach")
def test_real_sample_is_sane_and_releases_the_host_port():
    s = metrics.read_system_sample()
    assert s["pressure"] in (1, 2, 4, None) and s["memoryTotalMiB"] > 1000 and 0 < s["memoryUsedMiB"] <= s["memoryTotalMiB"]
    import ctypes
    lib = M._DARWIN_LIBSYSTEM
    calls = []
    real = lib.mach_port_deallocate
    # Counting through a wrapper object: the real function is looked up on the CDLL by attribute
    class Spy:
        def __getattr__(self, name):
            fn = getattr(lib, name)
            if name == "mach_port_deallocate":
                def wrapped(*a):
                    calls.append(a)
                    return fn(*a)
                return wrapped
            return fn
    with mock.patch.object(M, "_DARWIN_LIBSYSTEM", Spy()):
        metrics.read_system_sample()
    assert len(calls) == 1


@pytest.mark.parametrize("page", [4096, 16384])
def test_speculative_pages_are_not_counted_twice(page):
    gib = 1 << 30
    total = 16 * gib
    free, spec, ext, purg = 100000, 6914, 200000, 5000
    got = metrics.memory_used_bytes(total, page, free, spec, ext, purg)
    assert got == total - ((free - spec) + ext + purg) * page  # vm_stat's "Pages free" = free_count - speculative_count
    assert metrics.memory_used_bytes(total, page, free, spec, ext, purg) - metrics.memory_used_bytes(total, page, free, 0, ext, purg) == spec * page
    assert metrics.memory_used_bytes(total, page, 10, 50, 0, 0) == total  # never below zero free pages
