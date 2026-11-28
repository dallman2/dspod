"""Tests for the OS-independent parts of ca_spike.py.

Run anywhere:  python -m unittest spikes/coreaudio/test_ca_spike.py
"""

import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
import ca_spike as cs  # noqa: E402


def buffer_list(*channels: int) -> bytes:
    """Build a 64-bit AudioBufferList with the given channels per buffer."""
    b = struct.pack("=I", len(channels)) + b"\0" * 4  # count + padding
    for ch in channels:
        b += struct.pack("=IIQ", ch, 0, 0)
    return b


class FakeBackend:
    """In-memory stand-in for the CoreAudio property API."""

    name = "fake"

    def __init__(self):
        self.props: dict[tuple[int, int, int], bytes] = {}
        self.cf: dict[int, object] = {}
        self._next_ptr = 0x1000
        self.notes = {}

    def put(self, obj, sel, value: bytes, scope=cs.SCOPE_GLOBAL):
        self.props[(obj, sel, scope)] = value

    def put_cf(self, obj, sel, value, scope=cs.SCOPE_GLOBAL):
        self._next_ptr += 8
        self.cf[self._next_ptr] = value
        self.put(obj, sel, struct.pack("=Q", self._next_ptr), scope)

    def has(self, obj, sel, scope=cs.SCOPE_GLOBAL, elem=0):
        return (obj, sel, scope) in self.props

    def get(self, obj, sel, scope=cs.SCOPE_GLOBAL, elem=0):
        try:
            return self.props[(obj, sel, scope)]
        except KeyError:
            raise cs.CAError(f"get {cs.fourcc_str(sel)}", cs.fourcc("who?"))

    def cf_from_pointer(self, ptr):
        return self.cf.get(ptr)


def add_device(fb, dev_id, name, uid, transport, ins=(), outs=()):
    fb.put_cf(dev_id, cs.P_NAME, name)
    fb.put_cf(dev_id, cs.P_UID, uid)
    fb.put_cf(dev_id, cs.P_MANUFACTURER, "Test")
    fb.put(dev_id, cs.P_TRANSPORT, struct.pack("=I", cs.fourcc(transport)))
    fb.put(dev_id, cs.P_ALIVE, struct.pack("=I", 1))
    fb.put(dev_id, cs.P_STREAM_CONFIG, buffer_list(*ins), cs.SCOPE_INPUT)
    fb.put(dev_id, cs.P_STREAM_CONFIG, buffer_list(*outs), cs.SCOPE_OUTPUT)
    fb.put(dev_id, cs.P_NOMINAL_RATE, struct.pack("=d", 48000.0))
    fb.put(dev_id, cs.P_AVAILABLE_RATES, struct.pack("=4d", 44100, 44100, 48000, 48000))


class PureHelpers(unittest.TestCase):
    def test_fourcc_roundtrip(self):
        self.assertEqual(cs.fourcc("dev#"), 0x64657623)
        self.assertEqual(cs.fourcc_str(cs.fourcc("who?")), "who?")
        self.assertIsNone(cs.fourcc_str(-50))
        self.assertEqual(cs.status_str(cs.fourcc("!obj")), f"{cs.fourcc('!obj')} ('!obj')")

    def test_buffer_list(self):
        self.assertEqual(cs.decode_buffer_list_channels(buffer_list(2, 2)), [2, 2])
        self.assertEqual(cs.decode_buffer_list_channels(buffer_list()), [])
        self.assertEqual(cs.decode_buffer_list_channels(b""), [])

    def test_value_ranges(self):
        raw = struct.pack("=4d", 44100, 44100, 8000, 96000)
        self.assertEqual(cs.decode_value_ranges(raw), [(44100, 44100), (8000, 96000)])

    def test_match_device_exact_only(self):
        devs = [
            {"name": "AudioBox USB 96", "uid": "ab1"},
            {"name": "Twin", "uid": "t1"},
            {"name": "Twin", "uid": "t2"},
        ]
        self.assertEqual(cs.match_device(devs, "ab1")["name"], "AudioBox USB 96")
        self.assertEqual(cs.match_device(devs, "AudioBox USB 96")["uid"], "ab1")
        with self.assertRaises(LookupError):
            cs.match_device(devs, "audiobox")  # no fuzzy matching
        with self.assertRaises(LookupError) as ctx:
            cs.match_device(devs, "Twin")
        self.assertEqual(len(ctx.exception.args[1]), 2)
        self.assertEqual(cs.match_device(devs, "t2")["uid"], "t2")

    def test_channel_map(self):
        m = cs.channel_map(
            [
                {"uid": "a", "name": "A", "out_channels": 2},
                {"uid": "b", "name": "B", "out_channels": 1},
            ]
        )
        self.assertEqual([x["aggregate_out"] for x in m], [1, 2, 3])
        self.assertEqual([(x["subdevice_uid"], x["subdevice_out"]) for x in m], [("a", 1), ("a", 2), ("b", 1)])

    def test_aggregate_description(self):
        d = cs.build_aggregate_description("Out", "io.macdsp.spike.out", ["a", "b"], "a", drift=True, private=False)
        self.assertEqual(d["master"], "a")
        self.assertEqual(d["private"], 0)
        self.assertEqual(d["subdevices"], [{"uid": "a", "drift": 0}, {"uid": "b", "drift": 1}])
        with self.assertRaises(ValueError):
            cs.build_aggregate_description("Out", "x", ["a"], "z", True, False)

    def test_slug(self):
        self.assertEqual(cs.slug("macdsp Out #1"), "macdsp-out-1")


class DeviceModel(unittest.TestCase):
    def setUp(self):
        fb = FakeBackend()
        fb.put(cs.SYSTEM_OBJECT, cs.P_DEVICES, struct.pack("=3I", 10, 20, 30))
        add_device(fb, 10, "BlackHole 2ch", "BlackHole2ch_UID", "virt", ins=(2,), outs=(2,))
        add_device(fb, 20, "AudioBox USB 96", "ab-uid", "usb ", ins=(2,), outs=(2,))
        add_device(fb, 30, "macdsp-out", "io.macdsp.spike.macdsp-out", "grup", outs=(2, 2))
        add_device(fb, 40, "Other USB", "other-uid", "usb ", outs=(2,))
        fb.put_cf(30, cs.P_AGG_COMPOSITION, {"uid": "io.macdsp.spike.macdsp-out"})
        fb.put_cf(30, cs.P_AGG_FULL_SUBDEVICES, ["ab-uid", "other-uid"])
        fb.put_cf(30, cs.P_AGG_MAIN_SUBDEVICE, "ab-uid")
        fb.put(30, cs.P_AGG_ACTIVE_SUBDEVICES, struct.pack("=2I", 20, 40))
        self.fb = fb
        self.ca = cs.CA(fb)

    def test_device_fields(self):
        d = self.ca.device(20)
        self.assertEqual(d["name"], "AudioBox USB 96")
        self.assertEqual(d["transport"], "usb")
        self.assertEqual((d["in_channels"], d["out_channels"]), (2, 2))
        self.assertEqual(d["available_rates"], [44100.0, 48000.0])
        self.assertNotIn("errors", d)

    def test_aggregate_channel_map(self):
        agg = self.ca.device(30)["aggregate"]
        self.assertTrue(agg["channel_map_consistent"])
        self.assertEqual(agg["missing_subdevices"], [])
        self.assertEqual(agg["channel_map"][2]["subdevice_uid"], "other-uid")

    def test_aggregate_with_unplugged_subdevice(self):
        self.fb.put(30, cs.P_AGG_ACTIVE_SUBDEVICES, struct.pack("=I", 20))
        agg = self.ca.device(30)["aggregate"]
        self.assertEqual(agg["missing_subdevices"], ["other-uid"])
        self.assertFalse(agg["channel_map_consistent"])  # device still claims 4 outs

    def test_field_errors_are_recorded_not_raised(self):
        del self.fb.props[(20, cs.P_NOMINAL_RATE, cs.SCOPE_GLOBAL)]
        d = self.ca.device(20)
        self.assertIn("nominal_rate", d["errors"])
        self.assertEqual(d["name"], "AudioBox USB 96")

    def test_find(self):
        self.assertEqual(self.ca.find("ab-uid")["id"], 20)


if __name__ == "__main__":
    unittest.main()
