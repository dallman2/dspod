# Spike: CoreAudio from Python (PyObjC)

**Question:** can macdsp do all its CoreAudio work from plain Python, with no
compiled helper? This spike covers risk 2 in
[`docs/architecture.md`](../../docs/architecture.md) §13 (aggregate creation,
channel order, hot-plug) plus the default-output and sample-rate calls that
`system-output` and `doctor` will need.

`ca_spike.py` is a single throwaway script. Every command prints JSON.
It has two backends so one run tells us both "does PyObjC work?" and "if not,
does the fallback?":

- `--backend pyobjc` (default): PyObjC's CoreAudio bindings.
- `--backend ctypes`: calls the CoreAudio C functions directly. It uses PyObjC
  only to convert CoreFoundation strings and dictionaries. It's still pure
  Python, with no compiler needed.

## What's already known (checked without a Mac)

- `pyobjc-framework-CoreAudio` 13.1 wraps everything needed:
  `AudioObjectGetPropertyData`/`SetPropertyData`/`GetPropertyDataSize`/`HasProperty`
  and `AudioHardwareCreateAggregateDevice`/`DestroyAggregateDevice`.
- PyObjC's own tests check those signatures but **never read a real property**.
  The value comes back as a raw `void*` buffer, and the docs don't say whether
  you pass a buffer in or get one back. The spike tries both and records which
  worked in `backend_notes`.
- CoreAudio hands strings and dictionaries back as CF pointers inside that
  buffer. The spike converts them with PyObjC. One reference per read is
  leaked, which is fine for a spike but must be fixed in the real module.
- The byte-level decoding (buffer lists, channel maps, sample-rate ranges,
  exact-match device lookup) is unit-tested here against a fake backend:
  `python3 -m unittest spikes/coreaudio/test_ca_spike.py` (12 tests, any OS).

## Setup (on the Mac)

Needs Python 3.11+. macOS's built-in `python3` is too old, so the easiest route
is [uv](https://docs.astral.sh/uv/):

```bash
cd dspod
alias spike='uv run --python 3.12 --with pyobjc-framework-CoreAudio python spikes/coreaudio/ca_spike.py'
spike --help
```

Spike state (the remembered original output device) goes in `~/.macdsp-spike/`.
Every aggregate the spike creates has a UID starting with `io.macdsp.spike.`,
and `agg-destroy` refuses to touch anything else.

**If audio goes missing at any point:** run `spike output-restore`, or pick
your normal output in System Settings › Sound.
`spike agg-destroy <name>` removes a test aggregate. Audio MIDI Setup can
also delete it.

## Experiments

Run them in order and save each command's JSON output. Paste the outputs back
(or commit them to `spikes/coreaudio/results/`).

### E1: Read-only self-test (both backends)
```bash
spike selftest > e1-pyobjc.json
spike --backend ctypes selftest > e1-ctypes.json
```
**Pass:** every `checks.*.ok` is true and `field_errors` is empty (or only
contains properties a device genuinely lacks). `blackhole_2ch` is non-null if
BlackHole is installed.
**Record:** `backend_notes`.

### E2: Device list sanity
```bash
spike list
```
Plug and unplug headphones and run it again.
**Check:**
- The AudioBox shows as `usb` with 2 outputs.
- BlackHole shows as `virtual`.
- Built-in speakers show as `builtin`.
- Does "External Headphones" appear and disappear as its own device, or is it
  the same device switching? (This decides how strict the built-in rule needs
  to be.)

### E3: Default output
```bash
spike output-get
spike output-set "BlackHole 2ch" --system-sounds   # the Mac goes silent; that's expected
spike output-get                                   # and check System Settings › Sound
spike output-restore
```
**Pass:** readback matches, System Settings agrees, and restore brings sound
back. **Record:** `readback_secs`.

### E4: Sample rate
```bash
spike set-rate "<AudioBox exact name>" 44100
spike set-rate "<AudioBox exact name>" 48000
spike set-rate "BlackHole 2ch" 48000
```
**Pass:** `ok: true` each time. **Record:** `settled_secs`.

### E5: Aggregate create / inspect / persistence
You need two output devices. If the AudioBox is the only interface, use the
built-in speakers *for this test only* (`--allow-builtin`). We're testing the
API here, not the routing.

```bash
spike agg-create --name "spike out" \
  --device "<AudioBox exact name>" --device "<built-in speakers exact name>" \
  --clock "<AudioBox exact name>" --allow-builtin > e5-create.json
spike agg-list > e5-list-new-process.json     # separate process: does it persist?
```
Open Audio MIDI Setup and check: the device exists, the clock source is the
AudioBox, and drift correction is ticked on the built-in only.

**Pass:**
- `ready: true`
- `subdevice_order_matches_request: true`
- `aggregate.channel_map_consistent: true`
- `aggregate.main_subdevice_uid` is the AudioBox
- composition `drift` is 0 on the AudioBox and 1 on the other
- `agg-list` from the new process still shows it

Then test channel-order control: destroy it, re-create it with the two
`--device` flags swapped, and confirm `channel_map` flips.

If `ready` is false, run the same create again with `--set-after` and keep
both outputs.

### E6: Hot-plug
With the E5 aggregate present:
```bash
spike watch --seconds 120 > e6-watch.jsonl
```
While it runs:
1. Unplug the AudioBox, wait about 10 s, plug it back in.
2. Plug in headphones, then unplug them.

**Record:**
- Does the aggregate stay listed?
- Does the AudioBox drop out of `active_subdevices` and come back?
- Does the aggregate's `out_channels` change?
- Does the default output change by itself?
- Does the AudioBox get the same UID back? (It should; device IDs may change.)

### E7: Destroy
```bash
spike agg-destroy "spike out"
spike agg-list
```
**Pass:** it's gone (`gone_secs` recorded) and Audio MIDI Setup agrees.

### E8: Persistence across reboot (optional)
Create an aggregate, reboot, run `spike agg-list`, then destroy it.

### E9: Repeat E3–E7 with `--backend ctypes`
Only needed if anything failed on the PyObjC backend.

## Deciding

| Result | Decision |
| :--- | :--- |
| E1, E3, E4, E5, E7 pass on `pyobjc` | Build macdsp's `coreaudio/` module on PyObjC as planned. |
| PyObjC fails on property reads or aggregates, but `ctypes` passes | Same plan in pure Python: `ctypes` for the CoreAudio calls, PyObjC only for CF conversion. No helper. |
| Aggregate creation fails on both, or channel order can't be controlled | Revisit the Swift helper for aggregate creation only. |

E6 doesn't decide the language. It feeds `doctor`'s `aggregate_health` check
and the hot-plug behaviour in the architecture.

## Results

_Fill in after running. macOS version, Mac model, Python, PyObjC version._

| Exp | pyobjc | ctypes | Notes |
| :--- | :--- | :--- | :--- |
| E1 | | | |
| E2 | | | |
| E3 | | | |
| E4 | | | |
| E5 | | | |
| E6 | | | |
| E7 | | | |
| E8 | | | |
