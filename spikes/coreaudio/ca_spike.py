#!/usr/bin/env python3
"""CoreAudio spike for macdsp.

Answers one question: can macdsp do everything it needs with CoreAudio from
plain Python (PyObjC), without a compiled helper?

Covers:
  * listing devices (name, UID, transport, channel counts, rates, alive)
  * reading / setting the default output device
  * setting a device's nominal sample rate
  * creating, inspecting and destroying a *public* aggregate device
  * watching for hot-plug changes (polling)

Every command prints JSON. Two backends are available:
  --backend pyobjc   (default) the PyObjC CoreAudio bindings
  --backend ctypes   calls the CoreAudio C API directly; uses PyObjC only to
                     turn CoreFoundation objects into Python values

This is throwaway spike code: one file, argparse, no macdsp package imports.
The pure helpers at the top have no macOS dependency and are unit-tested on
any OS (see test_ca_spike.py).
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import struct
import sys
import time
from pathlib import Path
from typing import Any, Callable, Iterable

# --------------------------------------------------------------------------
# Pure helpers (no macOS needed)
# --------------------------------------------------------------------------


def fourcc(s: str) -> int:
    b = s.encode("ascii")
    if len(b) != 4:
        raise ValueError(f"fourcc needs 4 chars: {s!r}")
    return struct.unpack(">I", b)[0]


def fourcc_str(v: int) -> str | None:
    b = struct.pack(">I", v & 0xFFFFFFFF)
    if all(32 <= c < 127 for c in b):
        return b.decode("ascii")
    return None


def status_str(status: int) -> str:
    s = fourcc_str(status)
    return f"{status} ('{s}')" if s else str(status)


SYSTEM_OBJECT = 1
SCOPE_GLOBAL = fourcc("glob")
SCOPE_INPUT = fourcc("inpt")
SCOPE_OUTPUT = fourcc("outp")
ELEMENT_MAIN = 0

# Property selectors (four-char codes from AudioHardware*.h)
P_DEVICES = fourcc("dev#")
P_DEFAULT_OUTPUT = fourcc("dOut")
P_DEFAULT_SYSTEM_OUTPUT = fourcc("sOut")
P_DEFAULT_INPUT = fourcc("dIn ")
P_NAME = fourcc("lnam")
P_MANUFACTURER = fourcc("lmak")
P_UID = fourcc("uid ")
P_TRANSPORT = fourcc("tran")
P_ALIVE = fourcc("livn")
P_STREAM_CONFIG = fourcc("slay")
P_NOMINAL_RATE = fourcc("nsrt")
P_AVAILABLE_RATES = fourcc("nsr#")
P_AGG_FULL_SUBDEVICES = fourcc("grup")
P_AGG_ACTIVE_SUBDEVICES = fourcc("agrp")
P_AGG_COMPOSITION = fourcc("acom")
P_AGG_MAIN_SUBDEVICE = fourcc("amst")
# probe-only properties
P_MODEL_UID = fourcc("muid")
P_CLOCK_DOMAIN = fourcc("clkd")
P_HIDDEN = fourcc("hidn")
P_RUNNING_SOMEWHERE = fourcc("gone")
P_HOG_MODE = fourcc("oink")
P_CAN_BE_DEFAULT = fourcc("dflt")
P_LATENCY = fourcc("ltnc")
P_SAFETY_OFFSET = fourcc("saft")
P_BUFFER_FRAMES = fourcc("fsiz")
P_BUFFER_FRAMES_RANGE = fourcc("fsz#")
P_DATA_SOURCE = fourcc("ssrc")
P_DATA_SOURCES = fourcc("ssc#")
P_VOLUME_SCALAR = fourcc("volm")
P_VOLUME_DB = fourcc("vdb ")
P_MUTE = fourcc("mute")
P_PREFERRED_STEREO = fourcc("dch2")
P_STREAMS = fourcc("stm#")
P_STREAM_START_CHANNEL = fourcc("schn")
P_STREAM_TERMINAL = fourcc("term")
P_STREAM_PHYS_FORMAT = fourcc("pft ")
P_STREAM_PHYS_FORMATS = fourcc("pfta")  # AvailablePhysicalFormats (ranged); 'pft#' is the deprecated plain-ASBD list

TRANSPORT = {
    0: "unknown",
    fourcc("bltn"): "builtin",
    fourcc("grup"): "aggregate",
    fourcc("virt"): "virtual",
    fourcc("usb "): "usb",
    fourcc("pci "): "pci",
    fourcc("1394"): "firewire",
    fourcc("blue"): "bluetooth",
    fourcc("blea"): "bluetooth_le",
    fourcc("hdmi"): "hdmi",
    fourcc("dprt"): "displayport",
    fourcc("airp"): "airplay",
    fourcc("eavb"): "avb",
    fourcc("thun"): "thunderbolt",
    fourcc("ntwk"): "network",
    fourcc("cont"): "continuity",
}

SPIKE_UID_PREFIX = "io.macdsp.spike."


def transport_name(code: int) -> str:
    return TRANSPORT.get(code) or fourcc_str(code) or str(code)


def decode_u32(b: bytes) -> int:
    return struct.unpack("=I", b[:4])[0]


def decode_u32_array(b: bytes) -> list[int]:
    n = len(b) // 4
    return list(struct.unpack(f"={n}I", b[: n * 4]))


def decode_f64(b: bytes) -> float:
    return struct.unpack("=d", b[:8])[0]


def decode_value_ranges(b: bytes) -> list[tuple[float, float]]:
    """AudioValueRange[] = {Float64 mMinimum; Float64 mMaximum;}[]"""
    n = len(b) // 16
    vals = struct.unpack(f"={n * 2}d", b[: n * 16])
    return [(vals[i * 2], vals[i * 2 + 1]) for i in range(n)]


def decode_pointer(b: bytes) -> int:
    return struct.unpack("=Q", b[:8])[0]


def decode_buffer_list_channels(b: bytes) -> list[int]:
    """Channels per buffer in an AudioBufferList (64-bit layout).

    struct AudioBufferList { UInt32 mNumberBuffers; AudioBuffer mBuffers[]; }
    struct AudioBuffer { UInt32 mNumberChannels; UInt32 mDataByteSize; void *mData; }

    AudioBuffer is 16 bytes with 8-byte alignment, so mBuffers starts at 8.
    """
    if len(b) < 4:
        return []
    n = decode_u32(b)
    out = []
    for i in range(n):
        off = 8 + i * 16
        if off + 4 > len(b):
            break
        out.append(struct.unpack("=I", b[off : off + 4])[0])
    return out


def decode_f32(b: bytes) -> float:
    return struct.unpack("=f", b[:4])[0]


def decode_i32(b: bytes) -> int:
    return struct.unpack("=i", b[:4])[0]


ASBD_FMT = "=dIIIIIIII"  # AudioStreamBasicDescription, 40 bytes
RANGED_ASBD_SIZE = struct.calcsize(ASBD_FMT) + 16  # + AudioValueRange


def decode_asbd(b: bytes) -> dict:
    rate, fmt_id, flags, bpp, fpp, bpf, ch, bits, _ = struct.unpack(ASBD_FMT, b[: struct.calcsize(ASBD_FMT)])
    return {"rate": rate, "format": fourcc_str(fmt_id) or fmt_id, "flags": flags, "channels": ch, "bits": bits}


def decode_ranged_formats(b: bytes) -> list[dict]:
    """AudioStreamRangedDescription[] = {ASBD mFormat; AudioValueRange mSampleRateRange;}[]"""
    out = []
    for i in range(len(b) // RANGED_ASBD_SIZE):
        chunk = b[i * RANGED_ASBD_SIZE : (i + 1) * RANGED_ASBD_SIZE]
        f = decode_asbd(chunk)
        lo, hi = struct.unpack("=2d", chunk[-16:])
        f["rate_range"] = [lo, hi]
        out.append(f)
    return out


def summarize_formats(formats: list[dict]) -> list[dict]:
    """Collapse a physical-format list to unique (channels, bits, format) with their rates."""
    groups: dict[tuple, set] = {}
    for f in formats:
        key = (f["channels"], f["bits"], f["format"])
        lo, hi = f["rate_range"]
        groups.setdefault(key, set()).update({lo, hi} if lo != hi else {lo})
    return [{"channels": c, "bits": b, "format": fmt, "rates": sorted(r)} for (c, b, fmt), r in sorted(groups.items(), key=str)]


USB_UID_PREFIX = "AppleUSBAudioEngine:"


def parse_usb_audio_uid(uid: str | None) -> dict | None:
    """Split an AppleUSBAudioEngine UID into its parts.

    Format: AppleUSBAudioEngine:<manufacturer>:<product>:<serial-or-locationID-hex>:<interfaces>
    Manufacturer/product may themselves contain ':', so split from the right.
    """
    if not uid or not uid.startswith(USB_UID_PREFIX):
        return None
    head, ident, ifaces = uid.rsplit(":", 2)
    mfr_product = head[len(USB_UID_PREFIX) :]
    mfr, _, product = mfr_product.partition(":")
    return {"manufacturer": mfr, "product": product, "ident": ident, "interfaces": ifaces}


def usb_match(uid: str | None, usb_devices: list[dict]) -> tuple[dict | None, str]:
    """Find the USB node behind a CoreAudio device and say how its UID is anchored.

    Returns (usb_node or None, identity) where identity is:
      "serial"   UID embeds the USB serial number: stable on any port
      "port"     UID embeds the USB locationID: changes if moved to another port
      "unknown"  USB audio UID we couldn't tie to a node
      "fixed"    not a USB audio UID (built-in, virtual, aggregate, ...)
    """
    parts = parse_usb_audio_uid(uid)
    if parts is None:
        return None, "fixed"
    ident = parts["ident"]
    for node in usb_devices:
        serial = node.get("serial")
        if serial and serial == ident:
            return node, "serial"
    try:
        loc = int(ident, 16)
    except ValueError:
        return None, "unknown"
    for node in usb_devices:
        if node.get("location_id") == loc:
            return node, "port"
    return None, "unknown"


def usb_nodes_from_ioreg(nodes: list[dict]) -> list[dict]:
    """Flatten `ioreg -a -r -c IOUSBHostDevice` output into plain dicts, skipping hubs."""
    out = []

    def walk(n: dict) -> None:
        if n.get("bDeviceClass") != 9 and "idVendor" in n:
            out.append(
                {
                    "name": n.get("USB Product Name") or n.get("kUSBProductString"),
                    "vendor": n.get("USB Vendor Name") or n.get("kUSBVendorString"),
                    "vendor_id": n.get("idVendor"),
                    "product_id": n.get("idProduct"),
                    "serial": n.get("USB Serial Number") or n.get("kUSBSerialNumberString"),
                    "location_id": n.get("locationID"),
                    "speed": {0: "low", 1: "full", 2: "high", 3: "super", 4: "super+"}.get(n.get("Device Speed"), n.get("Device Speed")),
                    "bcd_usb": n.get("bcdUSB"),
                    "configured": "kUSBCurrentConfiguration" in n,
                }
            )
        for child in n.get("IORegistryEntryChildren", []):
            walk(child)

    for n in nodes:
        walk(n)
    return out


def match_device(devices: list[dict], query: str) -> dict:
    """Exact match on UID first, then exact name. Never fuzzy.

    Raises LookupError with candidates if nothing or more than one matches.
    """
    by_uid = [d for d in devices if d.get("uid") == query]
    if len(by_uid) == 1:
        return by_uid[0]
    by_name = [d for d in devices if d.get("name") == query]
    if len(by_name) == 1:
        return by_name[0]
    if len(by_name) > 1:
        raise LookupError(
            f"name {query!r} is ambiguous; use a UID",
            [{"name": d["name"], "uid": d["uid"]} for d in by_name],
        )
    raise LookupError(
        f"no device with UID or name {query!r}",
        [{"name": d.get("name"), "uid": d.get("uid")} for d in devices],
    )


def channel_map(subdevices: list[dict]) -> list[dict]:
    """Aggregate output channel -> (sub-device, sub-device channel). 1-based.

    `subdevices` must be in aggregate order, each with uid, name, out_channels.
    """
    out = []
    n = 1
    for sd in subdevices:
        for ch in range(1, (sd.get("out_channels") or 0) + 1):
            out.append(
                {
                    "aggregate_out": n,
                    "subdevice_uid": sd["uid"],
                    "subdevice_name": sd.get("name"),
                    "subdevice_out": ch,
                }
            )
            n += 1
    return out


def slug(s: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", s.lower()).strip("-") or "agg"


def build_aggregate_description(
    name: str, uid: str, sub_uids: list[str], clock_uid: str, drift: bool, private: bool
) -> dict:
    """Composition dictionary for AudioHardwareCreateAggregateDevice.

    Keys are the literal string values of the kAudioAggregateDevice*Key /
    kAudioSubDevice*Key constants.
    """
    if clock_uid not in sub_uids:
        raise ValueError("clock device must be one of the sub-devices")
    return {
        "uid": uid,
        "name": name,
        "private": 1 if private else 0,
        "stacked": 0,
        "master": clock_uid,  # kAudioAggregateDeviceMainSubDeviceKey
        "subdevices": [
            {"uid": u, "drift": 1 if (drift and u != clock_uid) else 0}
            for u in sub_uids
        ],
    }


class CAError(Exception):
    def __init__(self, what: str, status: int):
        super().__init__(f"{what} failed: OSStatus {status_str(status)}")
        self.what = what
        self.status = status


# --------------------------------------------------------------------------
# CoreFoundation -> Python
# --------------------------------------------------------------------------


def _cf_to_py(o: Any) -> Any:
    import Foundation  # type: ignore

    if o is None:
        return None
    if isinstance(o, (bool, int, float, str)):
        # PyObjC hands NSString back as a str subclass; normalise it.
        return str(o) if isinstance(o, str) else o
    if isinstance(o, Foundation.NSDictionary):
        return {str(k): _cf_to_py(o[k]) for k in o.allKeys()}
    if isinstance(o, Foundation.NSArray):
        return [_cf_to_py(x) for x in o]
    if isinstance(o, Foundation.NSNumber):
        f = float(o)
        return int(f) if f.is_integer() else f
    return repr(o)


def _ns(o: Any) -> Any:
    """Python value -> real Foundation object (not a Python proxy)."""
    import Foundation  # type: ignore

    if isinstance(o, dict):
        d = Foundation.NSMutableDictionary.dictionary()
        for k, v in o.items():
            d[Foundation.NSString.stringWithString_(k)] = _ns(v)
        return d
    if isinstance(o, (list, tuple)):
        a = Foundation.NSMutableArray.array()
        for v in o:
            a.addObject_(_ns(v))
        return a
    if isinstance(o, bool):
        return Foundation.NSNumber.numberWithBool_(o)
    if isinstance(o, int):
        return Foundation.NSNumber.numberWithInt_(o)
    if isinstance(o, float):
        return Foundation.NSNumber.numberWithDouble_(o)
    if isinstance(o, str):
        return Foundation.NSString.stringWithString_(o)
    raise TypeError(f"cannot convert {type(o)} to Foundation")


# --------------------------------------------------------------------------
# Backends: raw property access
# --------------------------------------------------------------------------


class PyObjCBackend:
    name = "pyobjc"

    def __init__(self) -> None:
        import CoreAudio  # type: ignore
        import objc  # type: ignore

        self.ca = CoreAudio
        self.objc = objc
        # Which calling convention worked for void* out-buffers (spike finding).
        self.notes: dict[str, str] = {}

    def _addr(self, sel: int, scope: int, elem: int):
        return self.ca.AudioObjectPropertyAddress(sel, scope, elem)

    def has(self, obj: int, sel: int, scope: int = SCOPE_GLOBAL, elem: int = ELEMENT_MAIN) -> bool:
        return bool(self.ca.AudioObjectHasProperty(obj, self._addr(sel, scope, elem)))

    def size(self, obj: int, sel: int, scope: int = SCOPE_GLOBAL, elem: int = ELEMENT_MAIN) -> int:
        res = self.ca.AudioObjectGetPropertyDataSize(obj, self._addr(sel, scope, elem), 0, None, None)
        status, size = res[0], res[1]
        if status != 0:
            raise CAError(f"GetPropertyDataSize({fourcc_str(sel)})", status)
        return int(size)

    def get(self, obj: int, sel: int, scope: int = SCOPE_GLOBAL, elem: int = ELEMENT_MAIN) -> bytes:
        size = self.size(obj, sel, scope, elem)
        if size == 0:
            return b""
        addr = self._addr(sel, scope, elem)
        # PyObjC's metadata marks outData as a void* out-array sized by
        # ioDataSize. Whether it wants a caller buffer or allocates one itself
        # is exactly what this spike needs to find out, so try both and record
        # which worked.
        labels = ["bytearray", "None"]
        preferred = self.notes.get("get_out_buffer")
        if preferred in labels:
            labels.remove(preferred)
            labels.insert(0, preferred)
        last_exc: Exception | None = None
        for label in labels:
            buf = bytearray(size) if label == "bytearray" else None
            try:
                # inQualifierData must be objc.NULL: plain None makes PyObjC try to
                # convert it to a C array (sized by inQualifierDataSize) and fail.
                res = self.ca.AudioObjectGetPropertyData(obj, addr, 0, self.objc.NULL, size, buf)
            except (TypeError, ValueError) as exc:
                last_exc = exc
                continue
            status, out_size, data = res[0], res[1], res[2]
            if status != 0:
                raise CAError(f"GetPropertyData({fourcc_str(sel)})", status)
            if data is None or data is self.objc.NULL:
                data = buf
            raw = bytes(data)
            self.notes["get_out_buffer"] = label
            self.notes["get_return_type"] = type(res[2]).__name__
            return raw[: int(out_size)]
        raise RuntimeError(f"no PyObjC calling convention worked for GetPropertyData: {last_exc}")

    def set(self, obj: int, sel: int, data: bytes, scope: int = SCOPE_GLOBAL, elem: int = ELEMENT_MAIN) -> None:
        res = self.ca.AudioObjectSetPropertyData(obj, self._addr(sel, scope, elem), 0, self.objc.NULL, len(data), data)
        status = res[0] if isinstance(res, tuple) else res
        if status != 0:
            raise CAError(f"SetPropertyData({fourcc_str(sel)})", status)

    def create_aggregate(self, desc: dict) -> int:
        res = self.ca.AudioHardwareCreateAggregateDevice(_ns(desc), None)
        status, dev_id = res[0], res[1]
        if status != 0:
            raise CAError("AudioHardwareCreateAggregateDevice", status)
        return int(dev_id)

    def destroy_aggregate(self, dev_id: int) -> None:
        status = self.ca.AudioHardwareDestroyAggregateDevice(dev_id)
        if status != 0:
            raise CAError("AudioHardwareDestroyAggregateDevice", status)

    def cf_from_pointer(self, ptr: int) -> Any:
        if ptr == 0:
            return None
        # NOTE: CoreAudio returns CF objects at +1; this leaks one reference.
        # Fine for a short-lived CLI, must be handled in the real module.
        return _cf_to_py(self.objc.objc_object(c_void_p=ctypes.c_void_p(ptr)))

    def pointer_of(self, ns_obj: Any) -> int:
        return self.objc.pyobjc_id(ns_obj)


class _Addr(ctypes.Structure):
    _fields_ = [
        ("mSelector", ctypes.c_uint32),
        ("mScope", ctypes.c_uint32),
        ("mElement", ctypes.c_uint32),
    ]


class CtypesBackend:
    name = "ctypes"

    def __init__(self) -> None:
        import objc  # type: ignore  # for CF <-> Python only

        self.objc = objc
        self.notes: dict[str, str] = {}
        lib = ctypes.cdll.LoadLibrary("/System/Library/Frameworks/CoreAudio.framework/CoreAudio")
        u32, p = ctypes.c_uint32, ctypes.c_void_p
        pa = ctypes.POINTER(_Addr)
        pu32 = ctypes.POINTER(ctypes.c_uint32)

        def sig(fn, argtypes, restype=ctypes.c_int32):
            f = getattr(lib, fn)
            f.argtypes, f.restype = argtypes, restype
            return f

        self._has = sig("AudioObjectHasProperty", [u32, pa], ctypes.c_ubyte)
        self._size = sig("AudioObjectGetPropertyDataSize", [u32, pa, u32, p, pu32])
        self._get = sig("AudioObjectGetPropertyData", [u32, pa, u32, p, pu32, p])
        self._set = sig("AudioObjectSetPropertyData", [u32, pa, u32, p, u32, p])
        self._create = sig("AudioHardwareCreateAggregateDevice", [p, pu32])
        self._destroy = sig("AudioHardwareDestroyAggregateDevice", [u32])

    def has(self, obj, sel, scope=SCOPE_GLOBAL, elem=ELEMENT_MAIN) -> bool:
        a = _Addr(sel, scope, elem)
        return bool(self._has(obj, ctypes.byref(a)))

    def size(self, obj, sel, scope=SCOPE_GLOBAL, elem=ELEMENT_MAIN) -> int:
        a = _Addr(sel, scope, elem)
        n = ctypes.c_uint32(0)
        status = self._size(obj, ctypes.byref(a), 0, None, ctypes.byref(n))
        if status != 0:
            raise CAError(f"GetPropertyDataSize({fourcc_str(sel)})", status)
        return n.value

    def get(self, obj, sel, scope=SCOPE_GLOBAL, elem=ELEMENT_MAIN) -> bytes:
        size = self.size(obj, sel, scope, elem)
        if size == 0:
            return b""
        a = _Addr(sel, scope, elem)
        n = ctypes.c_uint32(size)
        buf = ctypes.create_string_buffer(size)
        status = self._get(obj, ctypes.byref(a), 0, None, ctypes.byref(n), buf)
        if status != 0:
            raise CAError(f"GetPropertyData({fourcc_str(sel)})", status)
        return buf.raw[: n.value]

    def set(self, obj, sel, data: bytes, scope=SCOPE_GLOBAL, elem=ELEMENT_MAIN) -> None:
        a = _Addr(sel, scope, elem)
        buf = ctypes.create_string_buffer(data, len(data))
        status = self._set(obj, ctypes.byref(a), 0, None, len(data), buf)
        if status != 0:
            raise CAError(f"SetPropertyData({fourcc_str(sel)})", status)

    def create_aggregate(self, desc: dict) -> int:
        d = _ns(desc)
        out = ctypes.c_uint32(0)
        status = self._create(ctypes.c_void_p(self.objc.pyobjc_id(d)), ctypes.byref(out))
        if status != 0:
            raise CAError("AudioHardwareCreateAggregateDevice", status)
        return out.value

    def destroy_aggregate(self, dev_id: int) -> None:
        status = self._destroy(dev_id)
        if status != 0:
            raise CAError("AudioHardwareDestroyAggregateDevice", status)

    def cf_from_pointer(self, ptr: int) -> Any:
        if ptr == 0:
            return None
        return _cf_to_py(self.objc.objc_object(c_void_p=ctypes.c_void_p(ptr)))

    def pointer_of(self, ns_obj: Any) -> int:
        return self.objc.pyobjc_id(ns_obj)


def make_backend(name: str):
    if sys.platform != "darwin":
        raise SystemExit(json.dumps({"ok": False, "error": "this spike must run on macOS"}))
    return {"pyobjc": PyObjCBackend, "ctypes": CtypesBackend}[name]()


# --------------------------------------------------------------------------
# Typed property access + device model
# --------------------------------------------------------------------------


class CA:
    def __init__(self, backend) -> None:
        self.b = backend

    # typed getters
    def u32(self, obj, sel, scope=SCOPE_GLOBAL) -> int:
        return decode_u32(self.b.get(obj, sel, scope))

    def u32s(self, obj, sel, scope=SCOPE_GLOBAL) -> list[int]:
        return decode_u32_array(self.b.get(obj, sel, scope))

    def f64(self, obj, sel, scope=SCOPE_GLOBAL) -> float:
        return decode_f64(self.b.get(obj, sel, scope))

    def cf(self, obj, sel, scope=SCOPE_GLOBAL) -> Any:
        raw = self.b.get(obj, sel, scope)
        return self.b.cf_from_pointer(decode_pointer(raw)) if raw else None

    def channels(self, obj, scope) -> int:
        if not self.b.has(obj, P_STREAM_CONFIG, scope):
            return 0
        return sum(decode_buffer_list_channels(self.b.get(obj, P_STREAM_CONFIG, scope)))

    # devices
    def device_ids(self) -> list[int]:
        return self.u32s(SYSTEM_OBJECT, P_DEVICES)

    def device(self, dev_id: int, detail: bool = True) -> dict:
        info: dict[str, Any] = {"id": dev_id}
        errors: dict[str, str] = {}

        def field(key, fn):
            try:
                info[key] = fn()
            except Exception as exc:  # spike: record, don't abort
                errors[key] = str(exc)

        field("name", lambda: self.cf(dev_id, P_NAME))
        field("uid", lambda: self.cf(dev_id, P_UID))
        field("manufacturer", lambda: self.cf(dev_id, P_MANUFACTURER))
        field("transport", lambda: transport_name(self.u32(dev_id, P_TRANSPORT)))
        field("alive", lambda: bool(self.u32(dev_id, P_ALIVE)))
        field("in_channels", lambda: self.channels(dev_id, SCOPE_INPUT))
        field("out_channels", lambda: self.channels(dev_id, SCOPE_OUTPUT))
        if detail:
            field("nominal_rate", lambda: self.f64(dev_id, P_NOMINAL_RATE))
            field(
                "available_rates",
                lambda: sorted({r for lo, hi in decode_value_ranges(self.b.get(dev_id, P_AVAILABLE_RATES)) for r in (lo, hi)}),
            )
        if info.get("transport") == "aggregate" and detail:
            field("aggregate", lambda: self.aggregate(dev_id))
        if errors:
            info["errors"] = errors
        return info

    def devices(self, detail: bool = True) -> list[dict]:
        return [self.device(i, detail) for i in self.device_ids()]

    def aggregate(self, dev_id: int) -> dict:
        agg: dict[str, Any] = {}
        agg["composition"] = self.cf(dev_id, P_AGG_COMPOSITION)
        agg["full_subdevice_uids"] = self.cf(dev_id, P_AGG_FULL_SUBDEVICES)
        agg["main_subdevice_uid"] = self.cf(dev_id, P_AGG_MAIN_SUBDEVICE)
        active = []
        for sid in self.u32s(dev_id, P_AGG_ACTIVE_SUBDEVICES):
            d = self.device(sid, detail=False)
            active.append({k: d.get(k) for k in ("id", "uid", "name", "transport", "alive", "out_channels")})
        agg["active_subdevices"] = active
        agg["channel_map"] = channel_map(active)
        own_out = self.channels(dev_id, SCOPE_OUTPUT)
        agg["channel_map_consistent"] = len(agg["channel_map"]) == own_out
        full = agg["full_subdevice_uids"] or []
        agg["missing_subdevices"] = [u for u in full if u not in {a["uid"] for a in active}]
        return agg

    def probe(self, dev_id: int, usb_devices: list[dict]) -> dict:
        """Everything macdsp's device-support strategy needs to know about one device. Read-only."""
        info = self.device(dev_id, detail=True)
        errors: dict[str, str] = info.pop("errors", {})
        b = self.b
        out = SCOPE_OUTPUT

        def field(key, fn, scope=SCOPE_GLOBAL, sel=None):
            if sel is not None and not b.has(dev_id, sel, scope):
                return  # property genuinely absent: leave the key out
            try:
                info[key] = fn()
            except Exception as exc:
                errors[key] = str(exc)

        field("model_uid", lambda: self.cf(dev_id, P_MODEL_UID), sel=P_MODEL_UID)
        field("clock_domain", lambda: self.u32(dev_id, P_CLOCK_DOMAIN), sel=P_CLOCK_DOMAIN)
        field("hidden", lambda: bool(self.u32(dev_id, P_HIDDEN)), sel=P_HIDDEN)
        field("running_somewhere", lambda: bool(self.u32(dev_id, P_RUNNING_SOMEWHERE)), sel=P_RUNNING_SOMEWHERE)
        field("hog_pid", lambda: decode_i32(b.get(dev_id, P_HOG_MODE)), sel=P_HOG_MODE)
        field("buffer_frames", lambda: self.u32(dev_id, P_BUFFER_FRAMES), sel=P_BUFFER_FRAMES)
        field("buffer_frames_range", lambda: decode_value_ranges(b.get(dev_id, P_BUFFER_FRAMES_RANGE))[0], sel=P_BUFFER_FRAMES_RANGE)

        if info.get("out_channels"):
            o: dict[str, Any] = {}
            info["output"] = o

            def ofield(key, fn, sel, elem=ELEMENT_MAIN):
                if not b.has(dev_id, sel, out, elem):
                    return
                try:
                    o[key] = fn()
                except Exception as exc:
                    errors[f"output.{key}"] = str(exc)

            ofield("can_be_default", lambda: bool(decode_u32(b.get(dev_id, P_CAN_BE_DEFAULT, out))), P_CAN_BE_DEFAULT)
            ofield("latency_frames", lambda: decode_u32(b.get(dev_id, P_LATENCY, out)), P_LATENCY)
            ofield("safety_offset_frames", lambda: decode_u32(b.get(dev_id, P_SAFETY_OFFSET, out)), P_SAFETY_OFFSET)
            ofield("preferred_stereo", lambda: decode_u32_array(b.get(dev_id, P_PREFERRED_STEREO, out)), P_PREFERRED_STEREO)
            ofield("data_source", lambda: fourcc_str(decode_u32(b.get(dev_id, P_DATA_SOURCE, out))), P_DATA_SOURCE)
            ofield("data_sources", lambda: [fourcc_str(x) for x in decode_u32_array(b.get(dev_id, P_DATA_SOURCES, out))], P_DATA_SOURCES)
            # Hardware volume/mute: element 0 is the master, 1..n are channels.
            vols, mutes = {}, {}
            for elem in range(0, info["out_channels"] + 1):
                try:
                    if b.has(dev_id, P_VOLUME_SCALAR, out, elem):
                        v = {"scalar": round(decode_f32(b.get(dev_id, P_VOLUME_SCALAR, out, elem)), 4)}
                        if b.has(dev_id, P_VOLUME_DB, out, elem):
                            v["db"] = round(decode_f32(b.get(dev_id, P_VOLUME_DB, out, elem)), 2)
                        vols["master" if elem == 0 else str(elem)] = v
                    if b.has(dev_id, P_MUTE, out, elem):
                        mutes["master" if elem == 0 else str(elem)] = bool(decode_u32(b.get(dev_id, P_MUTE, out, elem)))
                except Exception as exc:
                    errors[f"output.volume[{elem}]"] = str(exc)
            o["hw_volume"] = vols or None
            o["hw_mute"] = mutes or None
            streams = []
            try:
                stream_ids = decode_u32_array(b.get(dev_id, P_STREAMS, out)) if b.has(dev_id, P_STREAMS, out) else []
            except Exception as exc:
                errors["output.streams"] = str(exc)
                stream_ids = []
            for sid in stream_ids:
                s: dict[str, Any] = {"id": sid}
                for key, sel, fn in (
                    ("start_channel", P_STREAM_START_CHANNEL, decode_u32),
                    ("terminal", P_STREAM_TERMINAL, lambda r: fourcc_str(decode_u32(r)) or decode_u32(r)),
                    ("latency_frames", P_LATENCY, decode_u32),
                    ("physical_format", P_STREAM_PHYS_FORMAT, decode_asbd),
                    ("formats", P_STREAM_PHYS_FORMATS, lambda r: summarize_formats(decode_ranged_formats(r))),
                ):
                    try:
                        if b.has(sid, sel):
                            s[key] = fn(b.get(sid, sel))
                    except Exception as exc:
                        errors[f"stream[{sid}].{key}"] = str(exc)
                streams.append(s)
            o["streams"] = streams

        node, identity = usb_match(info.get("uid"), usb_devices)
        info["identity"] = identity
        info["usb"] = node
        if errors:
            info["errors"] = errors
        return info

    def find(self, query: str) -> dict:
        return match_device(self.devices(detail=False), query)

    def summary(self, dev_id: int) -> dict:
        d = self.device(dev_id, detail=False)
        return {k: d.get(k) for k in ("id", "uid", "name", "transport")}


# --------------------------------------------------------------------------
# Commands
# --------------------------------------------------------------------------

STATE_DIR = Path(os.environ.get("MACDSP_SPIKE_STATE", Path.home() / ".macdsp-spike"))


def _wait(pred: Callable[[], Any], timeout: float, interval: float = 0.1) -> tuple[Any, float]:
    t0 = time.monotonic()
    while True:
        v = pred()
        if v:
            return v, time.monotonic() - t0
        if time.monotonic() - t0 > timeout:
            return v, time.monotonic() - t0
        time.sleep(interval)


def cmd_selftest(ca: CA, args) -> dict:
    """Read-only. Exercises every property type and reports what worked."""
    checks: dict[str, Any] = {}

    def check(name, fn):
        t0 = time.monotonic()
        try:
            v = fn()
            checks[name] = {"ok": True, "ms": round((time.monotonic() - t0) * 1000, 1), "value": v}
        except Exception as exc:
            checks[name] = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}

    check("device_ids", ca.device_ids)
    check("devices", lambda: ca.devices(detail=True))
    check("default_output", lambda: ca.summary(ca.u32(SYSTEM_OBJECT, P_DEFAULT_OUTPUT)))
    check("default_system_output", lambda: ca.summary(ca.u32(SYSTEM_OBJECT, P_DEFAULT_SYSTEM_OUTPUT)))
    check("default_input", lambda: ca.summary(ca.u32(SYSTEM_OBJECT, P_DEFAULT_INPUT)))
    devs = checks["devices"].get("value") or []
    check("blackhole_2ch", lambda: next(({"uid": d["uid"], "in": d.get("in_channels"), "out": d.get("out_channels")} for d in devs if d.get("name") == "BlackHole 2ch"), None))
    check("builtin_outputs", lambda: [d.get("name") for d in devs if d.get("transport") == "builtin" and d.get("out_channels")])
    field_errors = {d.get("name") or d["id"]: d["errors"] for d in devs if d.get("errors")}
    return {
        "platform": {"python": sys.version.split()[0], "macos": _macos_version(), "machine": os.uname().machine},
        "pyobjc": _pyobjc_version(),
        "checks": checks,
        "field_errors": field_errors,
        "backend_notes": getattr(ca.b, "notes", {}),
    }


def cmd_list(ca: CA, args) -> dict:
    return {"devices": ca.devices(detail=not args.brief)}


def read_usb_devices() -> tuple[list[dict], str | None]:
    """USB devices from IORegistry (no hubs), deduped by locationID. Never raises."""
    import plistlib
    import subprocess

    try:
        raw = subprocess.run(["ioreg", "-a", "-r", "-c", "IOUSBHostDevice"], capture_output=True, timeout=10, check=True).stdout
        nodes = plistlib.loads(raw) if raw.strip() else []
    except Exception as exc:
        return [], f"{type(exc).__name__}: {exc}"
    seen, out = set(), []
    for n in usb_nodes_from_ioreg(nodes if isinstance(nodes, list) else [nodes]):
        key = (n["location_id"], n["vendor_id"], n["product_id"])
        if key not in seen:
            seen.add(key)
            out.append(n)
    return out, None


def cmd_probe(ca: CA, args) -> dict:
    """Read-only: deep per-device facts for the device-support matrix."""
    usb, usb_error = read_usb_devices()
    if args.device:
        ids = [ca.find(args.device)["id"]]
    else:
        ids = [d["id"] for d in ca.devices(detail=False) if args.all or d.get("transport") != "aggregate"]
    probed = [ca.probe(i, usb) for i in ids]
    matched = {(p["usb"] or {}).get("location_id") for p in probed if p.get("usb")}
    return {
        "platform": {"python": sys.version.split()[0], "macos": _macos_version(), "machine": os.uname().machine},
        "devices": probed,
        # USB devices with no CoreAudio device. An audio interface here with configured=false is the
        # "plugged in but never configured" case (accessory approval pending, or something held it open).
        "usb_without_coreaudio": [n for n in usb if n["location_id"] not in matched] if not args.device else None,
        "usb_error": usb_error,
    }


def cmd_output_get(ca: CA, args) -> dict:
    return {
        "default_output": ca.summary(ca.u32(SYSTEM_OBJECT, P_DEFAULT_OUTPUT)),
        "default_system_output": ca.summary(ca.u32(SYSTEM_OBJECT, P_DEFAULT_SYSTEM_OUTPUT)),
    }


def _set_default(ca: CA, sel: int, dev_id: int) -> float:
    ca.b.set(SYSTEM_OBJECT, sel, struct.pack("=I", dev_id))
    _, secs = _wait(lambda: ca.u32(SYSTEM_OBJECT, sel) == dev_id, 2.0)
    return secs


def cmd_output_set(ca: CA, args) -> dict:
    target = ca.find(args.device)
    if not target.get("out_channels"):
        raise SystemExit(_err(f"{target['name']!r} has no output channels"))
    prev = {
        "default_output": ca.u32(SYSTEM_OBJECT, P_DEFAULT_OUTPUT),
        "default_system_output": ca.u32(SYSTEM_OBJECT, P_DEFAULT_SYSTEM_OUTPUT),
    }
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    prev_file = STATE_DIR / "previous_output.json"
    if not prev_file.exists():  # remember the *original* only
        prev_file.write_text(json.dumps({k: ca.summary(v) for k, v in prev.items()}))
    secs = _set_default(ca, P_DEFAULT_OUTPUT, target["id"])
    res = {"set": ca.summary(target["id"]), "readback_secs": round(secs, 3)}
    if args.system_sounds:
        res["system_sounds_readback_secs"] = round(_set_default(ca, P_DEFAULT_SYSTEM_OUTPUT, target["id"]), 3)
    res["now"] = cmd_output_get(ca, args)
    res["previous_saved_to"] = str(prev_file)
    return res


def cmd_output_restore(ca: CA, args) -> dict:
    prev_file = STATE_DIR / "previous_output.json"
    if not prev_file.exists():
        raise SystemExit(_err("nothing saved to restore"))
    prev = json.loads(prev_file.read_text())
    out = {}
    for key, sel in (("default_output", P_DEFAULT_OUTPUT), ("default_system_output", P_DEFAULT_SYSTEM_OUTPUT)):
        d = ca.find(prev[key]["uid"])
        _set_default(ca, sel, d["id"])
        out[key] = ca.summary(d["id"])
    prev_file.unlink()
    return {"restored": out}


def cmd_set_rate(ca: CA, args) -> dict:
    d = ca.find(args.device)
    before = ca.f64(d["id"], P_NOMINAL_RATE)
    ca.b.set(d["id"], P_NOMINAL_RATE, struct.pack("=d", float(args.rate)))
    settled, secs = _wait(lambda: ca.f64(d["id"], P_NOMINAL_RATE) == float(args.rate), 3.0)
    return {"device": ca.summary(d["id"]), "before": before, "after": ca.f64(d["id"], P_NOMINAL_RATE), "settled_secs": round(secs, 3), "ok": bool(settled)}


def cmd_agg_create(ca: CA, args) -> dict:
    devs = ca.devices(detail=False)
    subs = [match_device(devs, q) for q in args.device]
    if len({s["uid"] for s in subs}) != len(subs):
        raise SystemExit(_err("same device given twice"))
    for s in subs:
        if s.get("transport") == "virtual" and not args.allow_virtual:
            raise SystemExit(_err(f"{s['name']!r} is virtual (e.g. BlackHole); macdsp never puts it in a playback aggregate. --allow-virtual to override for testing"))
        if s.get("transport") == "builtin" and not args.allow_builtin:
            raise SystemExit(_err(f"{s['name']!r} is built-in; --allow-builtin to use it for testing"))
        if s.get("transport") == "aggregate":
            raise SystemExit(_err(f"{s['name']!r} is already an aggregate"))
    clock = match_device(subs, args.clock) if args.clock else subs[0]
    uid = args.uid or SPIKE_UID_PREFIX + slug(args.name)
    if any(d.get("uid") == uid for d in devs):
        raise SystemExit(_err(f"a device with UID {uid!r} already exists; destroy it first"))
    sub_uids = [s["uid"] for s in subs]
    desc = build_aggregate_description(args.name, uid, sub_uids, clock["uid"], drift=not args.no_drift, private=args.private)

    t0 = time.monotonic()
    if args.set_after:
        # Fallback path: create empty, then set sub-device list and main device.
        empty = {k: v for k, v in desc.items() if k not in ("subdevices", "master")}
        dev_id = ca.b.create_aggregate(empty)
        _wait(lambda: any(d.get("uid") == uid for d in ca.devices(detail=False)), 5.0)
        arr = _ns(sub_uids)
        ca.b.set(dev_id, P_AGG_FULL_SUBDEVICES, struct.pack("=Q", ca.b.pointer_of(arr)))
        time.sleep(0.2)
        main = _ns(clock["uid"])
        ca.b.set(dev_id, P_AGG_MAIN_SUBDEVICE, struct.pack("=Q", ca.b.pointer_of(main)))
    else:
        dev_id = ca.b.create_aggregate(desc)
    create_secs = time.monotonic() - t0

    expected_out = sum(s.get("out_channels") or 0 for s in subs)

    def ready():
        try:
            d = ca.device(dev_id, detail=False)
            return d if d.get("out_channels") == expected_out else None
        except Exception:
            return None

    got, ready_secs = _wait(ready, 5.0, 0.1)
    info = ca.device(dev_id, detail=True)
    agg = info.get("aggregate") or {}
    order_ok = [a["uid"] for a in agg.get("active_subdevices", [])] == sub_uids
    return {
        "created": {"id": dev_id, "uid": uid, "name": args.name},
        "requested": desc,
        "method": "set_after" if args.set_after else "description",
        "create_secs": round(create_secs, 3),
        "ready": bool(got),
        "ready_secs": round(ready_secs, 3),
        "expected_out_channels": expected_out,
        "subdevice_order_matches_request": order_ok,
        "device": info,
        "hint": None if got else "sub-devices missing or channel count wrong: retry with --set-after and report both results",
    }


def _spike_aggregates(ca: CA) -> list[dict]:
    return [d for d in ca.devices(detail=False) if d.get("transport") == "aggregate"]


def cmd_agg_list(ca: CA, args) -> dict:
    out = []
    for d in _spike_aggregates(ca):
        full = ca.device(d["id"], detail=True)
        full["created_by_spike"] = str(d.get("uid", "")).startswith(SPIKE_UID_PREFIX)
        out.append(full)
    return {"aggregates": out}


def cmd_agg_destroy(ca: CA, args) -> dict:
    d = match_device(_spike_aggregates(ca), args.device)
    if not str(d.get("uid", "")).startswith(SPIKE_UID_PREFIX) and not args.force:
        raise SystemExit(_err(f"{d['name']!r} was not created by this spike (UID {d['uid']!r}); --force to destroy anyway"))
    ca.b.destroy_aggregate(d["id"])
    _, secs = _wait(lambda: all(x.get("uid") != d["uid"] for x in ca.devices(detail=False)), 5.0)
    return {"destroyed": {"uid": d["uid"], "name": d["name"]}, "gone_secs": round(secs, 3)}


def _snapshot(ca: CA) -> dict:
    snap: dict[str, Any] = {}
    for d in ca.devices(detail=False):
        entry = {k: d.get(k) for k in ("name", "transport", "alive", "in_channels", "out_channels")}
        if d.get("transport") == "aggregate":
            try:
                entry["active_subdevices"] = [ca.summary(s)["uid"] for s in ca.u32s(d["id"], P_AGG_ACTIVE_SUBDEVICES)]
            except Exception as exc:
                entry["active_subdevices"] = f"error: {exc}"
        snap[d.get("uid") or str(d["id"])] = entry
    try:
        snap["__default_output__"] = ca.summary(ca.u32(SYSTEM_OBJECT, P_DEFAULT_OUTPUT))["uid"]
    except Exception as exc:
        snap["__default_output__"] = f"error: {exc}"
    return snap


def cmd_watch(ca: CA, args) -> None:
    """Prints one JSON line per change (JSON Lines), then a final summary."""
    t0 = time.monotonic()
    prev = _snapshot(ca)
    print(json.dumps({"t": 0.0, "event": "initial", "state": prev}), flush=True)
    events = 0
    while time.monotonic() - t0 < args.seconds:
        time.sleep(args.interval)
        try:
            cur = _snapshot(ca)
        except Exception as exc:
            print(json.dumps({"t": round(time.monotonic() - t0, 2), "event": "snapshot_error", "error": str(exc)}), flush=True)
            continue
        for key in sorted(set(prev) | set(cur)):
            if prev.get(key) != cur.get(key):
                events += 1
                kind = "added" if key not in prev else "removed" if key not in cur else "changed"
                print(json.dumps({"t": round(time.monotonic() - t0, 2), "event": kind, "key": key, "before": prev.get(key), "after": cur.get(key)}), flush=True)
        prev = cur
    print(json.dumps({"t": round(time.monotonic() - t0, 2), "event": "done", "changes": events}), flush=True)


# --------------------------------------------------------------------------
# Plumbing
# --------------------------------------------------------------------------


def _macos_version() -> str | None:
    try:
        import platform

        return platform.mac_ver()[0] or None
    except Exception:
        return None


def _pyobjc_version() -> str | None:
    try:
        import objc  # type: ignore

        return objc.__version__
    except Exception:
        return None


def _err(msg: str, **extra) -> str:
    return json.dumps({"ok": False, "error": msg, **extra}, indent=2)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="ca_spike", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--backend", choices=["pyobjc", "ctypes"], default="pyobjc")
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("selftest", help="read-only checks; paste the output back")

    s = sub.add_parser("list", help="list devices")
    s.add_argument("--brief", action="store_true")

    s = sub.add_parser("probe", help="read-only deep facts per device (identity, clock domain, formats, hw volume, USB)")
    s.add_argument("device", nargs="?", help="exact name or UID (default: every non-aggregate device)")
    s.add_argument("--all", action="store_true", help="include aggregates")

    sub.add_parser("output-get", help="show default output devices")
    s = sub.add_parser("output-set", help="set default output (remembers the original)")
    s.add_argument("device", help="exact name or UID")
    s.add_argument("--system-sounds", action="store_true", help="also move alert/system sounds")
    sub.add_parser("output-restore", help="go back to the original default output")

    s = sub.add_parser("set-rate", help="set a device's nominal sample rate")
    s.add_argument("device")
    s.add_argument("rate", type=float)

    s = sub.add_parser("agg-create", help="create a public aggregate device")
    s.add_argument("--name", required=True)
    s.add_argument("--uid", help=f"default: {SPIKE_UID_PREFIX}<name>")
    s.add_argument("--device", action="append", required=True, help="sub-device (exact name or UID), in channel order; repeat")
    s.add_argument("--clock", help="clock sub-device (default: first --device)")
    s.add_argument("--no-drift", action="store_true", help="disable drift correction on non-clock devices")
    s.add_argument("--private", action="store_true", help="private aggregate (disappears when this process exits)")
    s.add_argument("--set-after", action="store_true", help="fallback: create empty, then set sub-devices")
    s.add_argument("--allow-builtin", action="store_true")
    s.add_argument("--allow-virtual", action="store_true")

    sub.add_parser("agg-list", help="list aggregate devices with composition and channel map")
    s = sub.add_parser("agg-destroy", help="destroy a spike-created aggregate")
    s.add_argument("device", help="exact name or UID")
    s.add_argument("--force", action="store_true")

    s = sub.add_parser("watch", help="poll and print device changes (JSON Lines)")
    s.add_argument("--seconds", type=float, default=60)
    s.add_argument("--interval", type=float, default=0.5)
    return p


COMMANDS = {
    "selftest": cmd_selftest,
    "list": cmd_list,
    "probe": cmd_probe,
    "output-get": cmd_output_get,
    "output-set": cmd_output_set,
    "output-restore": cmd_output_restore,
    "set-rate": cmd_set_rate,
    "agg-create": cmd_agg_create,
    "agg-list": cmd_agg_list,
    "agg-destroy": cmd_agg_destroy,
    "watch": cmd_watch,
}


def main(argv: Iterable[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    ca = CA(make_backend(args.backend))
    try:
        result = COMMANDS[args.cmd](ca, args)
    except LookupError as exc:
        msg, *rest = exc.args
        print(_err(msg, candidates=rest[0] if rest else []))
        return 4
    except CAError as exc:
        print(_err(str(exc), status=exc.status, status_fourcc=fourcc_str(exc.status)))
        return 1
    if result is not None:
        print(json.dumps({"ok": True, "command": args.cmd, "backend": ca.b.name, **result}, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
