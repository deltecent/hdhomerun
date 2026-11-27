# hdhr_signal

A small command-line signal monitor for SiliconDust HDHomeRun network tuners.
It shows live signal strength, signal quality and symbol quality for each
tuner, can tune a free tuner to a channel for antenna aiming, survey a range
of RF channels, and view or rebuild the device's channel lineup.

Single file, Python 3 standard library only — nothing to install.

## Requirements

- Python 3.7+
- An HDHomeRun on the same network (discovery uses UDP broadcast; use `--ip`
  if broadcast doesn't reach the device)

## Quick start

```sh
chmod +x hdhr_signal.py
./hdhr_signal.py
```

With no arguments it discovers the HDHomeRun and shows a live, refreshing view
of every tuner. Press Ctrl-C to quit.

```
HDHomeRun 10ABCDEF  HDFX-4US hdhomerun_dvr_atsc  fw 20260326  @ 192.168.1.50
2026-11-27 11:25:57

Tuner 0  ch=8vsb:509000000  lock=8vsb  vch=49.3  (in use by 192.168.1.20)
    Signal Strength ██████████████████████████████ 100%
    Signal Quality  ██████████████████████████████ 100%
    Symbol Quality  ██████████████████████████████ 100%
    Bitrate: 1.66 Mbps   Packets/s: 155
    debug: 52-122/-126
    Programs:
      3: 49.1 WTVL
      4: 49.2 TVSN
      5: 49.3 HI
    tsid=0x23F5

Tuner 1  ch=none  lock=none
    (idle)
```

## Usage

### Monitoring

| Command | What it does |
|---|---|
| `./hdhr_signal.py` | Live view of all tuners |
| `./hdhr_signal.py --tuner 1` | Live view of one tuner |
| `./hdhr_signal.py --once` | Print one reading and exit |
| `./hdhr_signal.py --interval 0.5` | Refresh faster |

### Tuning (antenna aiming)

| Command | What it does |
|---|---|
| `./hdhr_signal.py --channel 28` | Tune a free tuner to RF channel 28 and monitor it |
| `./hdhr_signal.py --vchannel 3.1` | Tune by guide (virtual) channel number |
| `./hdhr_signal.py --tuner 2 --channel 28` | Use a specific tuner |

The tuner is released when the script exits. If `--tuner` is omitted, the
first free tuner is chosen automatically. A tuner that is in use by another
client (a TV, DVR, etc.) is never taken over — you'll get an error naming
who holds it instead.

`--vchannel` only works for channels already in the device's lineup; use
`--channel` with the RF number otherwise.

### RF survey

```sh
./hdhr_signal.py --scan 2-36             # all US broadcast channels
./hdhr_signal.py --scan 14-36 --settle 3 # wait longer per channel
```

Steps a free tuner through the range and prints lock type, strength, quality
and symbol quality for each RF channel. This does **not** change the device's
channel lineup. The default 1.5 s settle time is enough to detect lock; use
`--settle 3` or more for accurate symbol-quality numbers.

### Channel lineup

| Command | What it does |
|---|---|
| `./hdhr_signal.py --lineup` | Show the channel lineup saved on the device |
| `./hdhr_signal.py --rescan` | Run the device's own channel scan and save the new lineup |
| `./hdhr_signal.py --rescan --source Cable` | Scan for cable instead of antenna |

`--rescan` is the same scan the official HDHomeRun app performs. It replaces
the lineup stored on the device, which is what DVR and player apps (Channels,
Plex, etc.) read. It shows progress, then lists channels added (`+`) and
removed (`-`). Ctrl-C aborts the scan. After a rescan, refresh the source in
your player/DVR app so it picks up the new list.

### Device selection

| Option | Meaning |
|---|---|
| `--list` | List HDHomeRun devices found on the network |
| `--ip ADDR` | Connect to this address, skip discovery |
| `--id DEVICEID` | Pick a device by ID when several are found |
| `--map MAP` | Channel map for `--channel`/`--scan` (default `auto`; e.g. `us-bcast`, `us-cable`) |

## Reading the numbers

| Field | Meaning |
|---|---|
| **Signal Strength** (`ss`) | Total RF power in the channel's 6 MHz slot. Counts noise and interference too, so a high value alone does not mean a usable signal. |
| **Signal Quality** (`snq`) | Signal-to-noise ratio. This is what determines whether the tuner can lock. Below ~60% expect dropouts; 80%+ is solid. |
| **Symbol Quality** (`seq`) | Percentage of error-free data after demodulation. 100% means a clean picture; anything less means glitches. |
| **lock** | Modulation the tuner has locked to (`8vsb` for ATSC 1.0 broadcast, `qam256` etc. for cable), or `none`. |

Typical patterns:

- **High strength, 0 quality, no lock** — there is energy in the band but no
  decodable station: an empty channel with noise (common on low VHF, RF 2–6),
  an analog source, or interference.
- **High strength, fluctuating quality, intermittent lock** — the station is
  there but corrupted, usually by multipath (reflections) or tuner/preamp
  overload. Re-aim or relocate the antenna, or remove the preamp.
- **Low strength, low quality** — simply too weak; needs a better antenna,
  height, or aim.

### RF vs. virtual channels

The number shown in a TV guide (e.g. `3.1`) is the *virtual* channel, which a
station announces inside its broadcast. It is often different from the *RF*
channel it actually transmits on. `--scan` and the live view's `Programs:` list
show which virtual channels are carried on each RF channel; use the RF number
with `--channel` and the guide number with `--vchannel`.

## How it works

The script talks to the HDHomeRun using two interfaces the device exposes:

### Native control protocol (port 65001)

This is the same protocol SiliconDust's `hdhomerun_config` tool uses.

- **Discovery** — a UDP broadcast to port 65001 asking for any tuner device.
  Each HDHomeRun replies with its device ID, tuner count and base URL.
- **Get/Set** — a TCP connection to port 65001 used to read and write named
  variables, for example:

  | Variable | Use |
  |---|---|
  | `/tunerN/status` | `ch=… lock=… ss=… snq=… seq=… bps=… pps=…` |
  | `/tunerN/streaminfo` | Programs (virtual channels) on the tuned frequency, and the TSID |
  | `/tunerN/debug` | Extended diagnostics, including raw demodulator values |
  | `/tunerN/lockkey` | Who currently holds the tuner (`none` if free) |
  | `/tunerN/channel` | Set to `auto:28` to tune RF 28, `none` to release |
  | `/tunerN/vchannel` | Set to `3.1` to tune by virtual channel |
  | `/sys/model`, `/sys/hwmodel`, `/sys/version` | Device identification |

Packets are framed as `type (u16) | length (u16) | TLV payload | CRC32`, with
big-endian header fields and a little-endian CRC32 over the header and
payload. Payload items are tag/length/value, with names and values sent as
NUL-terminated strings.

### HTTP API (port 80)

Used for the channel lineup:

| Endpoint | Use |
|---|---|
| `GET /discover.json` | Device information |
| `GET /lineup.json` | The saved channel lineup |
| `GET /lineup_status.json` | Scan state, progress and available sources |
| `POST /lineup.post?scan=start&source=Antenna` | Start a channel scan |
| `POST /lineup.post?scan=abort` | Abort a running scan |

## Notes

- Tuning a tuner that a DVR later needs will make the DVR use another tuner (or
  fail if none is free). Keep monitoring sessions short on busy systems.
- The `debug:` line is shown raw; its format varies between HDHomeRun models
  and firmware versions.
- Tested with an HDHomeRun FLEX QUATRO (HDFX-4US) on ATSC 1.0 broadcast.
