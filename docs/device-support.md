# macdsp — Generic device support (draft 1)

**Goal:** an agent can point macdsp at basically any class-compliant audio
output device, alone or combined with others in an aggregate, and either get
it working or get a precise reason why not, with a fix or a `human_action`.

This builds on [`architecture.md`](architecture.md) (§6 HardwareProfile, §7
apply lifecycle, §9 `doctor`) and on what the CoreAudio spike measured
([`spikes/coreaudio/README.md`](../spikes/coreaudio/README.md)).

---

## 1. The proofing set

These are the devices we have to prove it against, and what each stresses.
Rows marked *expected* are from public specs and still need to be confirmed
with `probe` (§6).

| Device | What we know | What it stresses |
| :--- | :--- | :--- |
| PreSonus AudioBox USB | **Measured:** USB 1.1 full speed, 2 in / 2 out, 44.1/48 kHz, **no serial**, so the UID is tied to the port. | Baseline. Port-bound identity. Needed accessory approval. |
| Behringer Xenyx Q802USB | *Expected:* built-in USB codec chip (PCM2902-class): USB 1.1, 16-bit, ≤48 kHz, 2 in / 2 out, generic name like "USB Audio CODEC", no serial. | **Generic, non-unique name.** Low rate ceiling. USB playback returns through the mixer, so its "outputs" are a mixer bus, not discrete line outs. |
| Creative Sound Blaster X5 | *Expected:* UAC2, high-res (up to 384 kHz), several physical outputs, companion app with DSP/output modes. | Many formats, possibly several streams or data sources. Vendor DSP or output mode set outside macOS. |
| FX Audio DAC-X6 | *Expected:* output-only DAC/headphone amp, input selector (USB/optical/coax), analog volume knob. USB chip and rate ceiling vary by revision. | **Present but silent** if the selector isn't on USB. No hardware volume control. Generic name. |
| 2× USB-C → 3.5 mm dongles | *Expected:* identical twins: same name and model, probably no serial, hardware volume that may reset on replug, maybe a mic input. | **Two devices you can't tell apart except by port.** Cheap clocks (drift). Volume resets. |
| Built-in speakers / headphone jack | **Measured:** the headphone jack is a separate device that exists only while something is plugged in, and macOS switches the default output to it. | Already handled by the `--allow-builtin` rule. |

## 2. Principle: capabilities, not device models

macdsp has **no per-model code paths**. Every decision (rate, clock, drift,
identity, volume handling, health) comes from properties read at run time
through CoreAudio and IORegistry. A device works if its properties allow
it, so devices we never tested behave like the ones we did.

**No hints or quirks file.** What can't be detected is handled by
**progressive disclosure**:
- `devices show` reports the facts and the warnings that follow from them,
  for example "no hardware volume control: any analog knob on this device is
  a manual trim".
- `help <topic>` covers general situations (mixer returns, identical
  devices, DACs with input selectors).
- `explain <code>` covers every error and warning.

Together, these give the agent enough to ask the user the right question
("is the X6's input selector on USB?") without macdsp knowing the model.

## 3. Identity: finding the same device again

The spike showed what a USB audio UID is made of:
`AppleUSBAudioEngine:<maker>:<product>:<serial or USB locationID>:<interfaces>`.
A device with a serial number keeps its UID on any port. A device without
one (the AudioBox, probably the Q802 and the dongles) gets a **new UID on
every port**. Names aren't unique either: two dongles share one.

### Stored reference

`HardwareProfile` stores a `DeviceRef` for every device, not just a UID:

```yaml
uid: "AppleUSBAudioEngine:PreSonus Audio:AudioBox USB:100000:3,2"
name: "AudioBox USB"
model_uid: "..."            # kAudioDevicePropertyModelUID: shared by identical units
transport: usb
identity: port               # serial | port | fixed
usb: {vendor_id: 6479, product_id: 770, serial: null, location_id: 0x100000}
```

### Resolution (deterministic, never fuzzy)

When resolving hardware (§7 step 3 of the architecture):

1. The **exact UID** is present: use it.
2. `identity: serial`: the same vendor ID, product ID and serial is present
   (normally already caught by step 1).
3. `identity: port`: exactly **one** present device has the same
   vendor ID, product ID and model UID, **and** exactly one stored ref of
   that model is missing. Then **rebind** to it, and report it as a warning
   (`device_rebound`, old and new port) so the agent can tell the user.
4. No candidates: exit 4 with `human_action: connect_device`.
5. More than one candidate (the twins moved, or there's a third dongle):
   exit 4 `device_ambiguous`, listing each candidate's UID and port. The
   agent asks the user, or passes `--device <uid>`.

Twins need help from a person once. `macdsp devices identify <uid>` plays a
short, quiet, band-limited chirp on one device so the user can say "that's
the sub". After that, both are stored by UID and stay correct as long as
they stay in their ports.

Because `devices list` reports `name_unique: false` for shared names, an
agent knows it has to use the UID for those devices. This is the existing
"ambiguity is an error" rule, applied to identical hardware.

### Aggregates follow rebinds

A macdsp aggregate stores sub-device UIDs. If a rebind changes one, macdsp
**recreates its own aggregate** with the same UID, name, order and clock,
using the new sub-device UID. That's the fix for `aggregate_health`. macdsp
never edits aggregates it didn't create.

## 4. Policies (each is a default the user can override)

These follow principle 6: every default is reported in `defaulted`.

| Policy | Default | Why |
| :--- | :--- | :--- |
| **Sample rate** | 48000 if every playback device supports it, else 44100, else the highest common rate. No common rate: exit 3, listing each device's rates. macdsp sets each sub-device to the rate explicitly before building or using an aggregate. | Every device in the set is expected to do 48 kHz, and the Q802 tops out there. CamillaDSP's resampler covers the BlackHole side. Bit depth doesn't matter: CoreAudio converts from float. |
| **Clock device** | The device that carries `mains`; if that's ambiguous, the first device in order. | The mains carry the most content. Any choice works with drift correction. |
| **Drift correction** | On for every non-clock sub-device, **unless** it reports the same non-zero `clock_domain` as the clock device. | Avoids pointless resampling between devices that share a clock. |
| **Hardware volume** | **Decided:** digital unity (0 dB, unmuted) on every device with a CoreAudio volume control, set while the engine is muted. Analog knobs (Q802, AudioBox, DAC-X6) are the user's trims and are never asked about. | CamillaDSP does the volume, and the limiter assumes 0 dBFS = the device's full scale. |
| **Master volume** | **Decided:** the Mac volume keys drive CamillaDSP's main volume through the volume follower (architecture §4), across every device in the aggregate. | One volume control for the whole system, wherever the capture comes from. |
| **Device trim** | 0 dB. `devices trim <device> <dB>` sets a relative digital offset for all of that device's outputs (for example −60 dB). | Relative level between devices without touching hardware. |
| **Channel order** | The order of `--device` flags. | Measured: the aggregate's channel map follows sub-device order. |
| **Latency** | Read output latency, safety offset and stream latency per device, and suggest the difference as a starting delay in `calibrate delay` for multi-device setups. | Free first guess. The mic measurement refines it. |

## 5. New `doctor` checks

These add to architecture §9. All of them come from `probe` data:

| id | Check | On failure |
| :--- | :--- | :--- |
| `usb_unconfigured` | A profile device's vendor and product ID is on USB but has no CoreAudio device (`configured: false`). | `needs_human`: approve "Allow accessory to connect", replug, close apps holding the device (we saw Chrome do this). |
| `device_hogged` | `hog_pid` is another process. | `fail`: name the process. |
| `device_rebound` | A port-identity device was found on a different port. | `ok` with a warning, or `fail` if ambiguous (§3). |
| `hw_volume` | A device with a volume control isn't at unity or is muted (for example, a dongle reset itself on replug). | `fail` → `doctor --fix` puts it back to unity while muted. |
| `rate_mismatch` | A playback sub-device isn't at the profile rate. | `fail` → re-apply. |
| `data_source` | The output data source differs from the one stored. | warning |

## 6. Proofing plan

The spike's `probe` command (`spikes/coreaudio/ca_spike.py probe [device]`)
is read-only and records, per device: model UID, port-vs-serial identity,
USB vendor/product/serial/location/speed, clock domain, every physical
format (channels × bits × rates), hardware volume and mute per channel, data
sources, latency, safety offset, buffer range, and hog/busy state. It also
lists USB devices that have no CoreAudio device.

**Phase 0: characterise each device alone.** Probe each device on two
different ports, plus once after a replug. Record identity kind, rates, hardware
volume, clock domain and name uniqueness in the matrix below. Check by ear
that the X6 selector, X5 mode and Q802 USB return actually produce sound.

**Phase 1: playback through CamillaDSP, one device at a time.** 2-channel
passthrough at 48 kHz (and 44.1 on one device) for 10 min. Pass: no stop
reason, no xruns. This overlaps with architecture risk 3.

**Phase 2: aggregates.** Each pair proves something specific:

| Aggregate | Proves |
| :--- | :--- |
| **BlackHole 16ch → Q802 + dongle** (headline) | The FL Studio case: 16-channel capture, named inputs summed, sub on the dongle, 110 Hz and up on the Q802. The volume keys move both devices together. Analog trim on the Q802, digital unity on the dongle. |
| Dongle A + Dongle B | Twins: disambiguation, `identify`, and rebind refusing to guess. Worst-case drift (two cheap clocks). |
| Q802 + X5 | Rate intersection (the ≤48 kHz device beside a 384 kHz one). Generic name next to a branded one. |
| X6 + dongle | Output-only device in an aggregate. A device with no hardware volume next to one that has it. |
| AudioBox + dongle + dongle | Three sub-devices: 2.1 with mains on the AudioBox and the sub on a dongle, plus a spare. Channel map over three devices. |

Each aggregate: create, check the channel map, check the rate, unplug and
replug every member, and **move one member to another port** to exercise
rebind and aggregate recreation.

**Phase 3: long run.** Dongle A + Dongle B aggregate with BlackHole capture
for 2 h. Watch rate adjust, xruns and CPU (architecture risk 3, worst case).

### Matrix (fill in)

| Device | identity | name unique | rates | hw volume | clock domain | alone (P1) | in aggregate (P2) | replug | port move |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| AudioBox USB | port | yes | 44.1, 48 | ? | ? | | | ✅ (E6) | |
| Q802USB | | | | | | | | | |
| Sound Blaster X5 | | | | | | | | | |
| DAC-X6 | | | | | | | | | |
| Dongle A | | | | | | | | | |
| Dongle B | | | | | | | | | |

## 7. What "supported" means

A device is supported if `probe` shows at least one output stream, a common
rate with its partners, and it passes Phase 1. Anything else gets a precise
error and, where a person can fix it, a `human_action`. No silent fallbacks.

## 8. Decisions (2026-12-08)

1. **Hardware volume:** digital unity by default. Analog knobs are the user's
   trims. Relative device level is a digital device trim.
2. **Master volume:** the Mac volume keys control every output (architecture
   §4, risk 5).
3. **Auto-rebind** port-identity devices when the match is unique, with a
   warning. Ambiguity is still an error.
4. **Aggregates with three or more devices: in scope.** The driving case is
   a DAW multi-out over BlackHole 16ch split across the Q802 and a dongle.
5. **No hints file.** Progressive disclosure through `devices show`, `help`
   and `explain`.
