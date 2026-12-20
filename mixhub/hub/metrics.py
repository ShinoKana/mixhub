"""System-wide CPU / memory metrics (Mach / sysctl fast path, `vm_stat` fallback); unknown stays `None`."""
from __future__ import annotations

import os
import re
import subprocess
import sys
import threading
import time

LINUX_MEMINFO = "/proc/meminfo"


def _linux_memory(path: str) -> tuple[float, float, int] | None:
    """`(total_mb, used_mb, pressure_level)` from `/proc/meminfo`: used = MemTotal - MemAvailable; the pressure level
    maps the available share onto macOS's scale (`1` normal, `2` under 20 % available, `4` under 10 %)."""
    try:
        fields = {}
        with open(path, encoding="ascii", errors="replace") as f:
            for line in f:
                key, _, rest = line.partition(":")
                parts = rest.split()
                if parts and parts[0].isdigit():
                    fields[key] = int(parts[0])  # kB
        total, available = fields["MemTotal"], fields["MemAvailable"]
    except (OSError, KeyError):
        return None
    if total <= 0:
        return None
    share = available / total
    pressure = 4 if share < 0.10 else 2 if share < 0.20 else 1
    return round(total / 1024.0, 1), round(max(0, total - available) / 1024.0, 1), pressure


_SAMPLE_LOCK = threading.Lock()  # the web server's threads and the sidebar share one CPU baseline
PRESSURE_LEVELS = (1, 2, 4)  # kern.memorystatus_vm_pressure_level: normal, warning, critical; anything else is unknown
CPU_SAMPLE_MAX_GAP_S = 45.0  # two tick samples further apart than this say nothing about "now"


def cpu_percent_between(prev, cur) -> int | None:
    """Whole-machine CPU use between two `(user, system, idle, nice)` tick samples, `None` when it cannot be known:
    a sample is missing or malformed, a counter went back (reboot, 32-bit wrap), or no time passed. The kernel already
    sums every core into these four buckets, so the result is not divided by the core count."""
    try:
        p = [int(x) for x in prev]
        c = [int(x) for x in cur]
    except (TypeError, ValueError):
        return None
    if len(p) != 4 or len(c) != 4:
        return None
    d = [c[i] - p[i] for i in range(4)]
    if any(x < 0 for x in d):
        return None
    busy = d[0] + d[1] + d[3]
    total = busy + d[2]
    if total <= 0:
        return None
    return min(100, max(0, int(round(busy * 100.0 / total))))


def memory_used_bytes(total_bytes: int, page_size: int, free: int, speculative: int, external: int, purgeable: int) -> int:
    """Memory Used estimate: total minus free, file-backed (external) and purgeable pages. `free` is the kernel's
    `free_count`, which already contains the speculative pages, so they come off once (as `vm_stat`'s `Pages free` does)."""
    free_pages = max(0, int(free) - int(speculative))
    return max(0, int(total_bytes) - (free_pages + int(external) + int(purgeable)) * int(page_size))


def read_system_sample() -> dict | None:
    """Raw counters from the macOS Mach / sysctl fast path (no subprocess): `cpuTicks` (user, system, idle, nice),
    `bootSec`, `memoryUsedMiB`, `memoryTotalMiB`, `pressure` (1 / 2 / 4). A value that cannot be read is `None`; nothing
    is guessed. `None` for the whole sample off macOS or when the library cannot be loaded."""
    if sys.platform != "darwin":
        return None
    try:
        import ctypes
        import ctypes.util

        lib = getattr(SystemMetricsMixin, "_DARWIN_LIBSYSTEM", None)
        if lib is None:
            lib_path = ctypes.util.find_library("System") or "/usr/lib/libSystem.B.dylib"
            lib = ctypes.CDLL(lib_path)
            SystemMetricsMixin._DARWIN_LIBSYSTEM = lib

        def _sysctl(name: bytes, ctype):
            val = ctype(0)
            sz = ctypes.c_size_t(ctypes.sizeof(val))
            return int(val.value) if lib.sysctlbyname(name, ctypes.byref(val), ctypes.byref(sz), None, 0) == 0 else None

        class _VmStat64(ctypes.Structure):
            _fields_ = [
                ("free_count", ctypes.c_uint32),
                ("active_count", ctypes.c_uint32),
                ("inactive_count", ctypes.c_uint32),
                ("wire_count", ctypes.c_uint32),
                ("zero_fill_count", ctypes.c_uint64),
                ("reactivations", ctypes.c_uint64),
                ("pageins", ctypes.c_uint64),
                ("pageouts", ctypes.c_uint64),
                ("faults", ctypes.c_uint64),
                ("cow_faults", ctypes.c_uint64),
                ("lookups", ctypes.c_uint64),
                ("hits", ctypes.c_uint64),
                ("purges", ctypes.c_uint64),
                ("purgeable_count", ctypes.c_uint32),
                ("speculative_count", ctypes.c_uint32),
                ("decompressions", ctypes.c_uint64),
                ("compressions", ctypes.c_uint64),
                ("swapins", ctypes.c_uint64),
                ("swapouts", ctypes.c_uint64),
                ("compressor_page_count", ctypes.c_uint32),
                ("throttled_count", ctypes.c_uint32),
                ("external_page_count", ctypes.c_uint32),
                ("internal_page_count", ctypes.c_uint32),
                ("total_uncompressed_pages_in_compressor", ctypes.c_uint64),
            ]

        class _CpuLoadInfo(ctypes.Structure):
            _fields_ = [("cpu_ticks", ctypes.c_uint32 * 4)]

        class _TimeVal(ctypes.Structure):
            _fields_ = [("tv_sec", ctypes.c_long), ("tv_usec", ctypes.c_int32)]

        out: dict = {"cpuTicks": None, "bootSec": None, "memoryUsedMiB": None, "memoryTotalMiB": None, "pressure": None}
        tv = _TimeVal()
        tv_sz = ctypes.c_size_t(ctypes.sizeof(tv))
        if lib.sysctlbyname(b"kern.boottime", ctypes.byref(tv), ctypes.byref(tv_sz), None, 0) == 0 and tv.tv_sec > 0:
            out["bootSec"] = int(tv.tv_sec)
        pressure = _sysctl(b"kern.memorystatus_vm_pressure_level", ctypes.c_uint32)
        out["pressure"] = pressure if pressure in PRESSURE_LEVELS else None
        tot_bytes = _sysctl(b"hw.memsize", ctypes.c_uint64)
        page_size = _sysctl(b"hw.pagesize", ctypes.c_uint32)
        if tot_bytes and tot_bytes > 0:
            out["memoryTotalMiB"] = round(tot_bytes / (1024.0 * 1024.0), 1)

        # `mach_host_self()` hands out a new send right on every call; give it back on every path
        host_port = lib.mach_host_self()
        try:
            cpu_info = _CpuLoadInfo()
            cpu_cnt = ctypes.c_uint32(4)
            if lib.host_statistics(host_port, 3, ctypes.byref(cpu_info), ctypes.byref(cpu_cnt)) == 0:
                out["cpuTicks"] = tuple(int(x) for x in cpu_info.cpu_ticks)
            if tot_bytes and tot_bytes > 0 and page_size:
                vm = _VmStat64()
                vm_cnt = ctypes.c_uint32(ctypes.sizeof(vm) // ctypes.sizeof(ctypes.c_int32))
                if lib.host_statistics64(host_port, 4, ctypes.byref(vm), ctypes.byref(vm_cnt)) == 0:
                    used_bytes = memory_used_bytes(tot_bytes, page_size, vm.free_count, vm.speculative_count,
                                                   vm.external_page_count, vm.purgeable_count)
                    out["memoryUsedMiB"] = round(used_bytes / (1024.0 * 1024.0), 1)
        finally:
            try:
                task = ctypes.c_uint.in_dll(lib, "mach_task_self_")
                lib.mach_port_deallocate(task, host_port)
            except Exception:
                pass
        return out
    except Exception:
        return None


def _result(cpu: int | None, used: float | None, total: float | None, pressure: int | None) -> dict:
    pct = None
    if used is not None and total and total > 0:
        pct = min(100, max(0, int(round(used * 100.0 / total))))
    return {
        "sysCpuPercent": cpu,
        "sysMemoryUsedMB": used,
        "sysMemoryTotalMB": total,
        "sysMemoryPercent": pct,
        "sysMemoryPressureLevel": pressure,
    }


class SystemMetricsMixin:
    """System resource metrics with a 5 s class-level cache."""

    _SYS_METRICS_CACHE: dict = {"ts": 0.0, "data": None, "cpu_ticks": None, "cpu_boot": None, "cpu_ts": 0.0}

    @staticmethod
    def _darwin_fast_system_metrics() -> dict | None:
        """Zero-subprocess macOS collector built on `read_system_sample()`; CPU needs two samples, so the first is unknown."""
        sample = read_system_sample()
        if sample is None:
            return None
        cache = SystemMetricsMixin._SYS_METRICS_CACHE
        cur, boot, now = sample["cpuTicks"], sample["bootSec"], time.monotonic()
        cpu = None
        if cur is not None:
            prev = cache.get("cpu_ticks")
            if prev is not None and cache.get("cpu_boot") == boot and now - float(cache.get("cpu_ts") or 0.0) <= CPU_SAMPLE_MAX_GAP_S:
                cpu = cpu_percent_between(prev, cur)
            cache["cpu_ticks"], cache["cpu_boot"], cache["cpu_ts"] = cur, boot, now
        return _result(cpu, sample["memoryUsedMiB"], sample["memoryTotalMiB"], sample["pressure"])

    @staticmethod
    def get_system_resource_metrics(now_mono: float | None = None, force: bool = False) -> dict:
        with _SAMPLE_LOCK:
            return SystemMetricsMixin._collect_system_metrics(now_mono, force)

    @staticmethod
    def _collect_system_metrics(now_mono: float | None = None, force: bool = False) -> dict:
        """
        System-wide CPU % and a Memory Used estimate with the kernel's memory pressure; a value that cannot be read is
        `None` (never a made-up 0 / 16 GB / "normal"):
          - `sysCpuPercent`: whole-machine CPU use `0..100` between two samples; `None` until there are two (macOS), and
            on macOS never taken from load average or `ps`. Elsewhere `ps -A -o %cpu`.
          - `sysMemoryUsedMB`: macOS `Total - (Pages free + File-backed pages + Pages purgeable) * page_size`, with
            Pages free = `free_count - speculative_count` (the kernel counts speculative pages in `free_count`). An
            estimate: it need not match Activity Monitor's Memory Used byte for byte.
          - `sysMemoryTotalMB`: physical RAM. `sysMemoryPercent`: used / total, `None` when either is unknown.
          - `sysMemoryPressureLevel`: `kern.memorystatus_vm_pressure_level` (`1` normal, `2` warn, `4` critical), else `None`.
        Cached for `5.0s` so repeated calls cost 0.000ms.
        """
        now = time.monotonic() if now_mono is None else float(now_mono)
        cached = SystemMetricsMixin._SYS_METRICS_CACHE.get("data")
        if not force and cached is not None and (now - float(SystemMetricsMixin._SYS_METRICS_CACHE.get("ts", 0.0))) < 5.0:
            return dict(cached)

        if sys.platform == "darwin" and type(subprocess.check_output).__name__ == "function":
            fast_res = SystemMetricsMixin._darwin_fast_system_metrics()
            if fast_res is not None:
                SystemMetricsMixin._SYS_METRICS_CACHE["ts"] = now
                SystemMetricsMixin._SYS_METRICS_CACHE["data"] = fast_res
                return dict(fast_res)

        cpu_pct = None
        if sys.platform != "darwin":
            # `ps` %cpu is decayed per process, unlike the Mach interval figure: not used to stand in for it on macOS
            try:
                ncpu = max(1, os.cpu_count() or 1)
                ps_out = subprocess.check_output(["ps", "-A", "-o", "%cpu"], text=True, stderr=subprocess.DEVNULL, timeout=1.2)
                total_cpu = sum(float(ln.strip() or 0.0) for ln in ps_out.splitlines()[1:] if ln.strip().replace(".", "", 1).isdigit())
                cpu_pct = min(100, max(0, int(round(total_cpu / ncpu))))
            except Exception:
                cpu_pct = None

        mem_used_mb: float | None = None
        mem_total_mb: float | None = None
        pressure_level: int | None = None
        if sys.platform == "darwin":
            tot_bytes = 0
            try:
                tot_raw = subprocess.check_output(["sysctl", "-n", "hw.memsize"], text=True, stderr=subprocess.DEVNULL, timeout=0.8).strip()
                tot_bytes = int(tot_raw)
                mem_total_mb = round(tot_bytes / (1024.0 * 1024.0), 1)
            except Exception:
                tot_bytes = 0
            try:
                pres_raw = subprocess.check_output(
                    ["sysctl", "-n", "kern.memorystatus_vm_pressure_level"],
                    text=True,
                    stderr=subprocess.DEVNULL,
                    timeout=0.8,
                ).strip()
                if pres_raw.isdigit() and int(pres_raw) in PRESSURE_LEVELS:
                    pressure_level = int(pres_raw)
            except Exception:
                pressure_level = None
            try:
                vm_out = subprocess.check_output(["vm_stat"], text=True, stderr=subprocess.DEVNULL, timeout=0.8)
                ps_m = re.search(r"page size of (\d+) bytes", vm_out)
                page_size = int(ps_m.group(1)) if ps_m else 16384
                pages: dict[str, int] = {}
                for line in vm_out.splitlines()[1:]:
                    if ":" not in line:
                        continue
                    k, v = line.split(":", 1)
                    v_clean = v.strip().rstrip(".")
                    if v_clean.isdigit():
                        pages[k.strip().strip('"')] = int(v_clean)
                free_pages = pages.get("Pages free", 0)
                cached_pages = pages.get("File-backed pages", 0) + pages.get("Pages purgeable", 0)
                if tot_bytes > 0 and "File-backed pages" in pages:
                    used_bytes = max(0, tot_bytes - (free_pages + cached_pages) * page_size)
                    mem_used_mb = round(used_bytes / (1024.0 * 1024.0), 1)
                elif "Pages active" in pages:
                    used_pages = (
                        pages.get("Pages active", 0)
                        + pages.get("Pages wired down", 0)
                        + pages.get("Pages occupied by compressor", 0)
                        - pages.get("Pages purgeable", 0)
                    )
                    mem_used_mb = round(max(0, used_pages * page_size) / (1024.0 * 1024.0), 1)
            except Exception:
                mem_used_mb = None
        elif sys.platform.startswith("linux"):
            linux_mem = _linux_memory(LINUX_MEMINFO)
            if linux_mem is not None:
                mem_total_mb, mem_used_mb, pressure_level = linux_mem

        res = _result(cpu_pct, mem_used_mb, mem_total_mb, pressure_level)
        SystemMetricsMixin._SYS_METRICS_CACHE["ts"] = now
        SystemMetricsMixin._SYS_METRICS_CACHE["data"] = res
        return dict(res)

    system_metrics = staticmethod(get_system_resource_metrics)
