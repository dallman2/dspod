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

    def test_probe_tolerates_missing_properties(self):
        # The fake device has none of the probe-only properties: probe must still return, with no errors.
        p = self.ca.probe(20, [])
        self.assertEqual(p["name"], "AudioBox USB 96")
        self.assertEqual(p["identity"], "fixed")  # "ab-uid" isn't an AppleUSBAudioEngine UID
        self.assertEqual(p["output"]["streams"], [])
        self.assertIsNone(p["output"]["hw_volume"])
        self.assertNotIn("errors", p)


def ranged(channels, bits, lo, hi, rate=48000.0):
    asbd = struct.pack(cs.ASBD_FMT, rate, cs.fourcc("lpcm"), 9, channels * 4, 1, channels * 4, channels, bits, 0)
    return asbd + struct.pack("=2d", lo, hi)


AUDIOBOX_UID = "AppleUSBAudioEngine:PreSonus Audio:AudioBox USB:100000:3,2"


class ProbeHelpers(unittest.TestCase):
    def test_ranged_formats(self):
        raw = ranged(2, 16, 44100, 44100) + ranged(2, 16, 48000, 48000) + ranged(2, 24, 8000, 96000)
        self.assertEqual(cs.RANGED_ASBD_SIZE, 56)
        fs = cs.decode_ranged_formats(raw)
        self.assertEqual(len(fs), 3)
        self.assertEqual(fs[0]["format"], "lpcm")
        self.assertEqual(fs[2]["rate_range"], [8000.0, 96000.0])
        self.assertEqual(
            cs.summarize_formats(fs),
            [
                {"channels": 2, "bits": 16, "format": "lpcm", "rates": [44100.0, 48000.0]},
                {"channels": 2, "bits": 24, "format": "lpcm", "rates": [8000.0, 96000.0]},
            ],
        )

    def test_parse_usb_uid(self):
        p = cs.parse_usb_audio_uid(AUDIOBOX_UID)
        self.assertEqual(p, {"manufacturer": "PreSonus Audio", "product": "AudioBox USB", "ident": "100000", "interfaces": "3,2"})
        self.assertIsNone(cs.parse_usb_audio_uid("BuiltInSpeakerDevice"))
        self.assertIsNone(cs.parse_usb_audio_uid(None))
        # a ':' inside the product name must not shift ident/interfaces
        p = cs.parse_usb_audio_uid("AppleUSBAudioEngine:Acme:DAC: Pro:SN123:1,2")
        self.assertEqual((p["product"], p["ident"], p["interfaces"]), ("DAC: Pro", "SN123", "1,2"))

    def test_usb_match_port_vs_serial(self):
        usb = [
            {"name": "AudioBox USB", "serial": None, "location_id": 0x100000},
            {"name": "DDJ-FLX4", "serial": "SN0001", "location_id": 0x140000},
        ]
        node, ident = cs.usb_match(AUDIOBOX_UID, usb)
        self.assertEqual((node["name"], ident), ("AudioBox USB", "port"))
        node, ident = cs.usb_match("AppleUSBAudioEngine:AlphaTheta Corporation:DDJ-FLX4:SN0001:2,1", usb)
        self.assertEqual((node["name"], ident), ("DDJ-FLX4", "serial"))
        # same AudioBox, moved to another port: its old UID no longer resolves
        self.assertEqual(cs.usb_match(AUDIOBOX_UID.replace("100000", "140000"), usb[:1]), (None, "unknown"))
        self.assertEqual(cs.usb_match("BuiltInSpeakerDevice", usb), (None, "fixed"))

    def test_usb_nodes_from_ioreg_skips_hubs_and_walks_children(self):
        tree = [
            {
                "bDeviceClass": 9, "idVendor": 1507, "USB Product Name": "USB2.1 Hub", "locationID": 0x2100000,
                "IORegistryEntryChildren": [
                    {"bDeviceClass": 0, "idVendor": 6479, "idProduct": 770, "USB Product Name": "AudioBox USB",
                     "locationID": 0x2110000, "Device Speed": 1, "kUSBCurrentConfiguration": 1},
                ],
            },
            {"bDeviceClass": 0, "idVendor": 6479, "idProduct": 770, "locationID": 0x100000, "Device Speed": 1},
        ]
        nodes = cs.usb_nodes_from_ioreg(tree)
        self.assertEqual([n["name"] for n in nodes], ["AudioBox USB", None])
        self.assertTrue(nodes[0]["configured"])
        self.assertFalse(nodes[1]["configured"])  # enumerated but never configured (today's failure mode)
        self.assertEqual(nodes[0]["speed"], "full")


if __name__ == "__main__":
    unittest.main()
