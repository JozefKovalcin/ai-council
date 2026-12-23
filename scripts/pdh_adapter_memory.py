"""Sample Windows dedicated GPU adapter memory with a persistent PDH query."""

import argparse
import ctypes
from ctypes import wintypes
import json
from pathlib import Path
import sys
from time import monotonic, sleep, time_ns


COUNTER = r"\GPU Adapter Memory(*)\Dedicated Usage"
PDH_MORE_DATA = 0x800007D2
PDH_FMT_LARGE = 0x00000400


class FormattedValue(ctypes.Structure):
    # PDH_FMT_LARGE selects this 64-bit member of the native union.
    _fields_ = [("status", wintypes.DWORD), ("large_value", ctypes.c_longlong)]


class FormattedItem(ctypes.Structure):
    _fields_ = [("name", wintypes.LPWSTR), ("value", FormattedValue)]


def _check(status, operation):
    if status != 0:
        raise OSError(f"{operation} failed with status 0x{status:08X}")


class AdapterCounter:
    def __init__(self):
        self._pdh = ctypes.WinDLL("pdh.dll")
        handle_out = ctypes.POINTER(wintypes.HANDLE)
        dword_out = ctypes.POINTER(wintypes.DWORD)
        self._pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_size_t, handle_out]
        self._pdh.PdhOpenQueryW.restype = wintypes.DWORD
        self._pdh.PdhAddCounterW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, ctypes.c_size_t, handle_out]
        self._pdh.PdhAddCounterW.restype = wintypes.DWORD
        self._pdh.PdhCollectQueryData.argtypes = [wintypes.HANDLE]
        self._pdh.PdhCollectQueryData.restype = wintypes.DWORD
        self._pdh.PdhGetFormattedCounterArrayW.argtypes = [
            wintypes.HANDLE, wintypes.DWORD, dword_out, dword_out, ctypes.c_void_p,
        ]
        self._pdh.PdhGetFormattedCounterArrayW.restype = wintypes.DWORD
        self._pdh.PdhCloseQuery.argtypes = [wintypes.HANDLE]
        self._pdh.PdhCloseQuery.restype = wintypes.DWORD
        self._query = wintypes.HANDLE()
        self._counter = wintypes.HANDLE()

    def __enter__(self):
        _check(self._pdh.PdhOpenQueryW(None, 0, ctypes.byref(self._query)), "PdhOpenQueryW")
        try:
            _check(
                self._pdh.PdhAddCounterW(self._query, COUNTER, 0, ctypes.byref(self._counter)),
                "PdhAddCounterW",
            )
        except OSError:
            self._pdh.PdhCloseQuery(self._query)
            raise
        return self

    def __exit__(self, *_exception):
        self._pdh.PdhCloseQuery(self._query)

    def sample(self):
        # Use the same UTC clock as the benchmark's generation windows.
        started = time_ns()
        status = self._pdh.PdhCollectQueryData(self._query)
        collected_ms = (started + time_ns()) // 2_000_000
        _check(status, "PdhCollectQueryData")
        size = wintypes.DWORD()
        count = wintypes.DWORD()
        formatting = self._pdh.PdhGetFormattedCounterArrayW
        status = formatting(self._counter, PDH_FMT_LARGE, ctypes.byref(size), ctypes.byref(count), None)
        if status != PDH_MORE_DATA:
            _check(status, "PdhGetFormattedCounterArrayW sizing")
            return None
        buffer = ctypes.create_string_buffer(size.value)
        status = formatting(self._counter, PDH_FMT_LARGE, ctypes.byref(size), ctypes.byref(count), buffer)
        if status == PDH_MORE_DATA:
            return None
        _check(status, "PdhGetFormattedCounterArrayW")
        entries = ctypes.cast(buffer, ctypes.POINTER(FormattedItem))
        dedicated = {}
        for index in range(count.value):
            entry = entries[index]
            if entry.name and entry.value.status in (0, 1) and entry.value.large_value >= 0:
                dedicated[entry.name.lower()] = entry.value.large_value
        if dedicated:
            return {
                "unix_ms": collected_ms,
                "dedicated_bytes_by_adapter": dedicated,
            }
        return None


def capture(output, stop_file, ready_file, duration, interval):
    result = {"counter": COUNTER, "idle": [], "samples": []}
    with AdapterCounter() as counter:
        for _ in range(10):
            sample = counter.sample()
            if sample:
                result["idle"].append(sample)
                if len(result["idle"]) == 3:
                    break
            sleep(interval)
        if len(result["idle"]) < 3:
            raise OSError("PDH returned fewer than three valid idle samples")
        if ready_file:
            ready_file.touch(exist_ok=False)

        deadline = monotonic() + duration if duration is not None else float("inf")
        try:
            while monotonic() < deadline and (stop_file is None or not stop_file.exists()):
                start = monotonic()
                sample = counter.sample()
                if sample:
                    result["samples"].append(sample)
                sleep(max(0, interval - (monotonic() - start)))
        finally:
            output.write_text(json.dumps(result, indent=2), encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--stop-file", type=Path)
    parser.add_argument("--ready-file", type=Path)
    parser.add_argument("--duration", type=float)
    parser.add_argument("--interval-ms", type=int, default=100)
    args = parser.parse_args()
    if sys.platform != "win32":
        parser.error("Windows is required")
    if args.stop_file is None and args.duration is None:
        parser.error("provide --stop-file or --duration")
    if args.interval_ms < 10 or (args.duration is not None and not 0 < args.duration <= 3600):
        parser.error("use an interval of at least 10 ms and a duration between 0 and 3600 seconds")
    try:
        capture(args.output, args.stop_file, args.ready_file, args.duration, args.interval_ms / 1000)
    except OSError as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
