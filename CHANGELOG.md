# Changelog

Notable changes to HBlink3. This is the first tagged release; it establishes a
baseline of the current state rather than enumerating the project's full history.

## [Unreleased]

### Dashboard no longer sticks on "disconnected"

Every week or two, the dashboard would show HBlink3 as disconnected and stay that
way until it was restarted, with nothing in either log. If a browser opened or
closed the page while an update was going out to the browsers, the dashboard's
HBlink3 feed crashed. It dropped the connection and never reconnected, and the
crash went unlogged. The broadcast now tolerates browsers coming and going. An
event that can't be processed is logged and skipped, any other feed error is
logged and reconnects, and a background task that exits is logged.

### DMRC logins only on a `LOGIN: DMRC` system

MMDVMHost's `DMRC` packet is its link to a DMRGateway on the same machine
(`Type=Gateway`): no password, no challenge. Every `SERVER` system used to accept
it as a login, alongside password logins. Anyone who could forge a source address
could register a `REG_ACL`-permitted ID and send traffic, and a forged `DMRC` could
keep alive a repeater that had logged in with the passphrase.

A `SERVER` system now has `LOGIN: HBP` (the default) or `LOGIN: DMRC`, never both.
An `HBP` system refuses `DMRC` packets. A `DMRC` system takes only `DMRC` logins,
and HBlink3 warns at startup that it is unauthenticated, and louder still if its
`REG_ACL` does not list the permitted IDs. On a `DMRC` system:

- A repeater's 10 s `DMRC` re-send is its keepalive. Before, on a full system, it was
  refused as a second repeater, and the repeater logged in again every ~20 s (#5,
  fix from #6).
- A new port on the same address is followed. A new IP address can't take a repeater
  over: the repeater logs in again from there once the old registration times out.

`LOGIN: DMRC` is strongly discouraged, and it is transitional: it will be removed
in a future release, once MMDVMHost builds older than 20260713 (the last that send
`DMRC`) have fallen out of use. See CONFIGURING.md.

**Action required** only if MMDVMHost repeaters connect to you in `Type=Gateway`
mode. Move them to DMRGateway or `Type=Direct` with the passphrase, or, if you must,
give them their own system with `LOGIN: DMRC`.

### `UNIT` now applies to OpenBridge systems

A private call arriving over an OpenBridge system not listed in `UNIT` is now
refused, logged as `UNIT CALL NOT FORWARDED`, as it already was for HBP systems.
Before, such calls were forwarded anyway. A call to a subscriber the router had not
yet located raised an exception: its first frame was lost and the rest of the call
went wherever the system's previous private call had gone.

**Action required** to keep private calls flowing over OpenBridge: add the
OpenBridge system to `UNIT` in `rules.py`.

### Private calls from OpenBridge reach repeaters again

A private (unit) call arriving over OpenBridge was forwarded to HBP systems as a
53-byte DMRD packet, because OpenBridge frames carry no BER/RSSI trailer. Current
DMRGateway drops DMRD packets shorter than 55 bytes, so those calls never reached
repeaters behind it. Every OpenBridge frame now gets the two bytes as 0x00/0x00
("no reading") when it arrives, and they are removed again before a frame is sent
out over OpenBridge. Group calls from OpenBridge were not affected.

### XLX configuration errors stop at startup

A system with the older `XLXMODULE` setting logged in to xlxd normally but never
sent a module link, because the setting was silently ignored. It showed as
connected with no module. `XLXMODULE` and `MODE: XLXPEER` now stop HBlink3 at
startup with an error naming the replacement.

**Action required** if a stanza uses either one: change it to `MODE: OUTBOUND` and
`XLX_MODULE` with the module letter (`XLXMODULE: 4004` becomes `XLX_MODULE: D`),
and map the system to a bridge in `XLX_BRIDGES` in `rules.py`.

An XLX system with a `RADIO_ID` above 16777215, such as a 9-digit ID with an ESSID,
is also a startup error. It previously raised an exception after login and sent no
link.

Two more silent XLX failures now stop at startup. `LOOSE: False` kept the login
from completing, while the reflector still listed the connection with no module.
An `XLX_BRIDGES` entry with a mistyped bridge name created a new bridge with only
the XLX system on it, so its traffic went nowhere; an XLX system with no other
members on its bridge is now an error. Two XLX systems sharing a bridge of their
own are still accepted.

XLX reflector setup is now documented in `CONFIGURING.md`.

### OpenBridge passphrase is used whole

An OPENBRIDGE `PASSPHRASE` longer than 20 characters was silently cut to its
first 20 characters, so its HMAC never matched a peer that uses the whole key --
HBlink4 or BrandMeister. The OpenBridge spec sets no key length; the 20 bytes it
specifies are the HMAC signature. The passphrase is now used whole, up to 80
characters; a longer one stops HBlink3 at startup with an error. Links with a
passphrase of 20 characters or fewer are unaffected.

**Action required** if a passphrase is over 20 characters: both ends must use the
full passphrase. A peer that was matching HBlink3's truncation (another older
HBlink3) must be upgraded at the same time.

A discarded OpenBridge frame is now logged with its cause: a source address that
is not `TARGET_IP:TARGET_PORT` is reported as such, with both addresses, rather
than as an HMAC failure.

### Received signal (RSSI and BER) on the dashboard

The RSSI and BER bytes that HBP repeaters append to every DMRD frame were passed
through but never reported. The dashboard now shows them on the slot pill of a
call received from a repeater or hotspot: a 4-bar meter with the level in dBm,
then the bit error rate when there is one (green up to 2%, amber above, red at
5% and above). The pill keeps
the call's final reading through hang time. OpenBridge carries no signal bytes, so
calls arriving over OpenBridge never show one.

Reporting-feed changes, for other consumers:

- RX `stream_start` and `stream_end` may carry `rssi_dbm` (integer, negative dBm)
  and `ber_pct` (percent, one decimal). `stream_start` has the first frame's
  reading; `stream_end` has the last RSSI reading and the BER over the whole call.
- New `stream_update` event, RX only, with `system`, `stream_id`, `slot`, `trx`
  and the current `rssi_dbm` / `ber_pct`. Sent at most every 2 seconds per
  stream, and only when a value changed. Its BER covers the frames since the
  previous update; a field missing from an update means there is no reading now.
- A field is omitted whenever there is no reading. RSSI 0 on the wire is HBP's "no
  reading". BER is counted as MMDVMHost does (corrected bit errors out of 141 per
  voice frame) and omitted unless errors were counted, since a source that doesn't
  measure BER sends 0, which looks the same as an error-free frame.

### ACL drop log lines name the peer and the subscriber

A dropped call used to be logged with only the field the ACL matched on, so a
TGID drop read `CALL DROPPED WITH STREAM ID 2808369834 ON TGID 310999 BY SYSTEM
TS2 ACL` -- naming neither the repeater that sent the frame nor the radio that
keyed it. The `(%s)` at the front is the *configured system* the frame arrived
on (e.g. `REPEATERS`), not the peer, so there was nothing in the line to act
on: an operator seeing bad traffic had no way to tell who to go talk to.

Every ACL drop now logs the whole identity of the frame in one format, with the
ACL that rejected it named up front:

```
(REPEATERS) CALL DROPPED BY SYSTEM TS2 ACL -- PEER: 312000 SUBSCRIBER: 3129672 TGID: 310999 TS2 STREAM ID: 2808369834
```

This covers both the shared server/OUTBOUND path and OpenBridge. On an
OpenBridge the peer ID is the far-side *network's* ID rather than the
originating repeater, unless that network sends with `PRESERVE_SOURCE_PEER`, so
there the subscriber ID is the field that identifies the offender.

The per-stream dedup is unchanged: each dropped stream still logs once.

### NUL-padded config fields from a connecting repeater are stripped

The RPTC config blob is a fixed-width ASCII record that clients are expected to
space-pad -- DMRGateway emits the whole thing from one `%-8.8s%09u%09u...`
sprintf, and HBlink3's own peer mode uses `str.ljust()`. Some clients pad with
NUL instead. The login never cared, because the blob is sliced positionally, so
this surfaced only downstream: the reporting feed decoded each field with a bare
`.strip()`, which removes whitespace but **not** NUL, and the padding rode
through into the dashboard JSON as `"W0UK\u0000\u0000\u0000\u0000"` where
every other repeater appeared cleanly stripped. A consumer calling `float()` on
a NUL-padded latitude would also raise `ValueError` on that one peer.

- Reporting now strips NUL as well as whitespace from decoded config fields, so
  a dashboard sees the same clean text regardless of how a client padded.
- The repeater-facing log lines still print the raw bytes on purpose: a client
  padding the wrong way stays visible there for diagnosis.

### OUTBOUND config blob padded exactly as DMRGateway pads it

A system in `OUTBOUND` mode is itself the client sending the RPTC blob, and
DMRGateway builds that record with a single sprintf:

```
"%-8.8s%09u%09u%02u%02u%8.8s%9.9s%03d%-20.20s%-19.19s%c%-124.124s%-40.40s%-40.40s"
```

That is three conventions, not one, and `config.py` now applies all three via
`_pad_text` / `_pad_num` / `_pad_decimal`:

| conversion | fill | fields |
|---|---|---|
| `%-N.Ns` | left-justified, space | `CALLSIGN`, `LOCATION`, `DESCRIPTION`, `URL`, `SOFTWARE_ID`, `PACKAGE_ID` |
| `%0Nu` | right-justified, zero | `RX_FREQ`, `TX_FREQ`, `TX_POWER`, `COLORCODE`, `HEIGHT` |
| `%N.Ns` | right-justified, space | `LATITUDE`, `LONGITUDE` |

`TX_POWER`, `COLORCODE` and `HEIGHT` were already zero-filled. What changed is
the frequencies (previously space-filled on the right, so a value shorter than
nine digits was sent as `4448500` plus two trailing spaces rather than
`004448500`) and latitude and
longitude (previously left-justified). Values of the expected width — which is
every well-formed config — go out byte for byte as before; `tests/test_protocol.py`
now pins the assembled blob against that format string directly.

### OpenBridge both-slots extension removed — **breaking**

HBlink3 carried a local extension to OpenBridge (`BOTH_SLOTS`) that allowed traffic on
TS2, against the protocol's all-traffic-on-TS1 convention. It is gone, and the reason
is simply that **it gained no capability and created ways to cause problems.**

- **No capability gained.** A trunk multiplexes concurrent calls by stream id, not by
  timeslot, so a second slot adds no concurrency — HBlink3 keeps OpenBridge stream
  state keyed by stream id, with no slot dimension to relieve. And the one thing a
  slot could usefully express — *which local timeslot a talkgroup lands on* — was
  never the wire's job in the first place: the receiver decides that from the TGID,
  and in HBlink3 it already does, via the `TS` on a bridge's `REPEATER`/`SERVER`
  member. That path is untouched and always worked.
- **Problems created.** Only the receive half was ever implemented, so the extension
  was never functional end to end — a TS2 group frame was admitted and then discarded
  *silently* in routing. The global `TGID_TS1_ACL` is gated on slot 1, so an admitted
  TS2 frame also skipped it. The `(TGID, TS)` knob in `OBP_BRIDGES` could only make a
  row unmatchable, taking a talkgroup off the air with no diagnostic. And the
  documentation had drifted into describing the resulting gap as intent.
- **Nothing else implements it.** TS1 is forced on transmit by every known
  implementation — BrandMeister, DMR+, DMR Gateway, and HBlink4, which additionally
  *ignores* the received slot bit and derives local timeslot from its own per-OBP
  `talkgroup_slots` map. So the extension had no counterparty either.

Mechanics of the change:

- Group calls on an OpenBridge are **TS1 on the wire by protocol**. The local
  `BOTH_SLOTS` extension that admitted group frames on TS2 is gone: only the receive
  half was ever implemented (group egress has always forced the slot bit to 0), so no
  HBlink3 ever originated TS2 group traffic, and an admitted TS2 frame was discarded
  silently in routing. A group frame on TS2 is now **rejected at ingress with a log
  line** instead of being accepted and dropped without one.
- Unit (private) calls are TS1 on a trunk too, and the **`BOTH_SLOTS` setting is gone
  entirely** — removed from `hblink.cfg` parsing, so an existing key is simply ignored
  and the line can be deleted at your convenience. Unit egress now forces TS1
  unconditionally, and unit frames on TS2 are rejected at ingress alongside group
  frames. The whole slot check is back to what it was before the extension: all
  OpenBridge traffic is Slot 1.
- A `(TGID, TS)` row in `OBP_BRIDGES` is now a **startup ERROR** (TS is injected as
  `1`). Left in place, the field could only disagree with the wire and make the row
  unmatchable, taking a talkgroup off the air with no diagnostic. **Local** timeslot
  assignment is unchanged and lives where it always has: the `TS` on the bridge's
  `REPEATER`/`SERVER` member in `BRIDGES`, which `bridge.py` flips the slot bit to
  match. `tools/migrate_obp_rules.py` drops a moved member's TS with a WARNING.
- `hblink-SAMPLE.cfg` no longer ships a `BOTH_SLOTS` line.

## [3.0.0] — 2026-07-12

First tagged release. Highlights of the current state:

### Reporting & dashboard (event-driven overhaul)
- The daemon→dashboard feed is event-driven newline-delimited JSON. Repeater
  connect/disconnect and live call events are pushed **as they happen**; the full
  config/bridge state is resent only as a slow periodic resync + heartbeat (it used
  to be a full push every interval).
- Per-repeater **ping-loss** quality metric — surfaces a repeater that stays
  connected but drops keepalive pings (a lossy link → choppy audio), self-calibrated
  to each repeater's own ping cadence. Configured with `PING_LOSS_WINDOW` /
  `PING_LOSS_WARN` in `[GLOBAL]`; the dashboard golds a repeater's callsign at/above
  the warn threshold.
- Canonical event vocabulary: `repeater_connected` / `repeater_disconnected`,
  `stream_start` / `stream_end`.
- **Unix-socket transport** for a same-host dashboard (`REPORT_TRANSPORT=unix` +
  `REPORT_SOCKET`; dashboard side `HBLINK_TRANSPORT` / `HBLINK_SOCKET`), which
  retires the silently-severed-link failure class for local dashboards. Remote (TCP)
  dashboards gain TCP keepalive + a feed read-timeout so a dead link is detected.

### OpenBridge configuration model — **breaking**
- OpenBridge systems are configured in a per-OBP table
  `OBP_BRIDGES = { <obp system> : { <bridge> : <TGID> } }` in `rules.py`, **not** as
  inline `BRIDGES` members. OBP entries carry no ON/OFF/TIMEOUT triggers or real
  timeslot (a trunk has no RF user to key them). The table doubles as the
  fail-closed ingress/egress filter; a one-TGID-to-two-bridges fork is a startup
  **ERROR**, a cross-OpenBridge renumber a **WARNING**.
- Migration tool `tools/migrate_obp_rules.py` converts an old inline `rules.py`.

### System-mode terminology — **breaking**
- `MASTER` → **`SERVER`**, `PEER` / `CLIENT` → **`OUTBOUND`** (`OPENBRIDGE`
  unchanged). Update the `MODE:` line of each stanza in `hblink.cfg`.

### Documentation
- README (with an upgrade warning), INSTALL, CONFIGURING, ACLS, and the dashboard
  docs refreshed for all of the above.

[3.0.0]: https://github.com/n0mjs710/hblink3/releases/tag/v3.0.0
