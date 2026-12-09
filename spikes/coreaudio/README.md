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
  `python3 -m unittest spikes/coreaudio/test_ca_spike.py` (17 tests, any OS).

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

### E10: Device probe (for the generic-device matrix)
```bash
spike probe                      # every non-aggregate device, plus USB devices with no CoreAudio device
spike probe "<exact name or UID>" > results/devices/<slug>-<port>.json
```
Read-only. Records identity (`serial` / `port` / `fixed`), USB IDs, model
UID, clock domain, physical formats, hardware volume/mute, data sources and
latency. It feeds the matrix in
[`docs/device-support.md`](../../docs/device-support.md) §6. Run it for each
device on two ports.

## Deciding

| Result | Decision |
| :--- | :--- |
| E1, E3, E4, E5, E7 pass on `pyobjc` | Build macdsp's `coreaudio/` module on PyObjC as planned. |
| PyObjC fails on property reads or aggregates, but `ctypes` passes | Same plan in pure Python: `ctypes` for the CoreAudio calls, PyObjC only for CF conversion. No helper. |
| Aggregate creation fails on both, or channel order can't be controlled | Revisit the Swift helper for aggregate creation only. |

E6 doesn't decide the language. It feeds `doctor`'s `aggregate_health` check
and the hot-plug behaviour in the architecture.

## Results

Run 2026-12-08 on macOS 26.6 (25G72), Mac15,9 (Apple Silicon MacBook Pro),
Python 3.12.13 (via uv 0.11.7), PyObjC 13.1. Devices: PreSonus AudioBox USB,
MacBook Pro Speakers, BlackHole 2ch/16ch. Raw outputs are in
[`results/`](results/).

| Exp | pyobjc | ctypes | Notes |
| :--- | :--- | :--- | :--- |
| E1 | pass (after fix) | pass | Every check ok, `field_errors` empty, BlackHole 2ch found. Before the fix, every pyobjc read failed with `converting to a C array` (`e1-pyobjc-before-fix.json`); see Findings. |
| E2 | pass | – | AudioBox `usb` 2 in/2 out; BlackHole `virtual`; speakers `builtin`. External Headphones is a **separate device** (`BuiltInHeadphoneOutputDevice`) that comes and goes; the speakers stay listed. |
| E3 | pass | – | Main and system output set to BlackHole 2ch and read back by a separate process (`readback_secs` 0.0); `output-restore` put both back on the speakers. (System Settings wasn't checked during the silent window.) |
| E4 | pass | – | AudioBox 48000→44100→48000, BlackHole 44100→48000; `settled_secs` 0.101–0.107. |
| E5 | pass | – | `ready` true (create 0.083 s, ready 0.005 s), order matches, map consistent, AudioBox is main, drift 0/1 as requested, persists in a new process. Audio MIDI Setup confirmed: clock = AudioBox, drift on speakers only, order matches. Swapped order flips `channel_map` (create 0.092 s, ready 0.002 s). `--set-after` not needed. |
| E6 | observed | – | See Findings. Aggregate stays listed and self-heals; default output follows headphones but not the AudioBox. |
| E7 | pass | – | `gone_secs` 0.014 (0.034 for the earlier destroy); no `io.macdsp.spike.*` left. |
| E8 | skipped | – | Reboot test not run. |

E9 (repeat E3–E7 on ctypes) wasn't needed: nothing failed on pyobjc once the
script bug was fixed.

## Findings

- **Script fix (PyObjC).** `AudioObjectGetPropertyData` / `SetPropertyData`
  were called with `None` for `inQualifierData`. PyObjC treats that argument as
  a C array sized by `inQualifierDataSize`, and `None` fails with "converting
  to a C array". Passing `objc.NULL` fixes it (two lines in `ca_spike.py`).
  The real `coreaudio/` module needs the same.
- **Buffer convention (`backend_notes`):** `get_out_buffer: bytearray`,
  `get_return_type: bytearray`. Pass a `bytearray` of the right size in, and
  the filled `bytearray` comes back in the result tuple.
- **Timings:** aggregate create 0.083–0.092 s, ready 0.002–0.005 s (ready on
  first poll, no `--set-after` needed), destroy 0.014–0.034 s, sample-rate
  change ~0.1 s, default-output readback immediate.
- **Channel order is controllable.** The aggregate's output channels follow
  the order of the subdevice list in the description, independent of which
  device is the clock/main. Swapping the two `--device` flags flipped outputs
  1–2 and 3–4.
- **Hot-plug (E6):**
  - Unplugging the AudioBox removes it from the device list. The aggregate
    **stays listed**; `active_subdevices` drops to the speakers and
    `out_channels` goes 4 → 2 (in 2 → 0).
  - Replugging into the same port brings the AudioBox back with the **same
    UID**, and the aggregate heals itself (4 out, both subdevices active)
    with no action from us.
  - The default output did **not** change on AudioBox unplug/replug. It
    **did** change on its own to External Headphones when they were plugged
    in, and back to the speakers when they were removed.
  - `doctor`'s `aggregate_health` can compare `active_subdevices` and
    `out_channels` against the stored composition; polling with no run loop
    sees changes within the poll interval.
- **The USB device UID includes the port's location ID**
  (`AppleUSBAudioEngine:PreSonus Audio:AudioBox USB:100000:3,2`). On another
  port it's `…:140000:3,2`: a pre-existing user aggregate on this Mac
  references that UID, so it won't find the AudioBox on the current port. macdsp should match USB devices
  by name plus vendor/model (or warn when only the location part changed), not
  rely on the UID staying fixed.
- **Setup gotcha (not a spike issue):** at first the AudioBox showed up on USB
  but wasn't configured, so CoreAudio never listed it. Chrome had a USB user
  client open on it, and macOS's "Allow accessories to connect" approval was
  pending. After closing Chrome, restarting coreaudiod and approving the
  accessory, it showed up. `doctor` could detect "on USB but no audio device"
  through IORegistry and point at the accessory-approval setting.
- **Decision:** E1, E3, E4, E5 and E7 all pass on `pyobjc`, so build macdsp's
  `coreaudio/` module on **PyObjC as planned**, using `objc.NULL` for null
  pointer arguments and `bytearray` out-buffers. The ctypes backend also passes
  E1 and stays available as a fallback, but isn't needed. No Swift helper.
