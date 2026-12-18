#!/usr/bin/env python
#
###############################################################################
#   Copyright (C) 2016-2019 Cortney T. Buffington, N0MJS <n0mjs@me.com>
#
#   This program is free software; you can redistribute it and/or modify
#   it under the terms of the GNU General Public License as published by
#   the Free Software Foundation; either version 3 of the License, or
#   (at your option) any later version.
#
#   This program is distributed in the hope that it will be useful,
#   but WITHOUT ANY WARRANTY; without even the implied warranty of
#   MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See the
#   GNU General Public License for more details.
#
#   You should have received a copy of the GNU General Public License
#   along with this program; if not, write to the Free Software Foundation,
#   Inc., 51 Franklin Street, Fifth Floor, Boston, MA 02110-1301  USA
###############################################################################

'''
This program does very little on its own. It is intended to be used as a module
to build applications on top of the HomeBrew Repeater Protocol. By itself, it
will only act as a server or outbound client for the systems specified in its
configuration file (usually hblink.cfg). It is ALWAYS best practice to ensure
that this program works stand-alone before troubleshooting any applications that
use it. It has sufficient logging to be used standalone as a troubleshooting
application.
'''

# Specifig functions from modules we need
from binascii import b2a_hex as ahex
from binascii import a2b_hex as bhex
from random import randint
from hashlib import sha256, sha1
from hmac import new as hmac_new, compare_digest
from time import time
from collections import deque
import asyncio
import socket
import os
from bisect import bisect_right

# Other files we pull from -- this is mostly for readability and segmentation
import log
import config
from const import *
from bitarray import bitarray
from dmr_utils3 import bptc, golay
from dmr_utils3.const import BS_DATA_SYNC, LC_OPT_U
from dmr_utils3.utils import int_id, bytes_4, try_download, mk_id_dict

# Imports for the reporting server
import json

# The module needs logging logging, but handlers, etc. are controlled by the parent
import logging
logger = logging.getLogger(__name__)

# Does anybody read this stuff? There's a PEP somewhere that says I should do this.
__author__     = 'Cortney T. Buffington, N0MJS'
__copyright__  = 'Copyright (c) 2016-2019 Cortney T. Buffington, N0MJS and the K0USY Group'
__credits__    = 'Colin Durbridge, G4EML, Steve Zingman, N4IRS; Mike Zingman, N4IRR; Jonathan Naylor, G4KLX; Hans Barthen, DL5DI; Torsten Shultze, DG1HT'
__license__    = 'GNU GPLv3'
__maintainer__ = 'Cort Buffington, N0MJS'
__email__      = 'n0mjs@me.com'

# Global variables used whether we are a module or __main__
systems = {}

# How often the reporting server sends a full state resync (config/bridge) as a
# reconciliation safety net. Between resyncs it sends only granular deltas plus a
# tiny heartbeat -- state changes are event-driven, so the heavy full push no
# longer needs to run every REPORT_INTERVAL.
REPORT_RESYNC_SECONDS = 60

# The per-repeater ping-loss metric is a plain sliding window: the percentage of
# expected pings lost over the last GLOBAL['PING_LOSS_WINDOW'] minutes. Simple to
# explain ("3% loss over the last 5 minutes") and exact. See _note_ping /
# _ping_loss_pct. PING_WARMUP is how many initial gaps are observed to calibrate a
# repeater's ping cadence (median) before any loss is counted.
PING_WARMUP = 4

# A refused packet that its sender will keep sending (a DMRC every 10 s, an HBP login
# on a DMRC system) is logged once per source IP and reason every REFUSE_LOG_INTERVAL
# seconds, not every time. The record is cleared when it reaches REFUSE_LOG_MAX
# entries, so a flood from spoofed addresses cannot grow it without bound.
REFUSE_LOG_INTERVAL = 600
REFUSE_LOG_MAX = 1024

# MMDVMHost's DMRC packet: "DMRC", repeater ID, then callsign (8), RX and TX
# frequency (9 each), power (2), color code (2), slots (1), version (40) and
# software (40). MMDVMHost's CDMRGatewayNetwork::writeConfig, 2020-12 to 2026-07.
DMRC_LEN = 119

# Golay(20,8) slot type for a colour code and data type, as the 20 bits that sit
# either side of the sync in a DMR burst. dmr_utils3.const.SLOT_TYPE has these
# precomputed but only for colour code 1, and an XLX system uses whatever colour
# code its config declares.
def xlx_slot_type(_cc, _dtype):
    _st = bitarray(endian='big')
    _st.frombytes(golay.encode_2087(bytes([(_cc << 4) | _dtype])).to_bytes(3, 'big'))
    return _st[4:24]

# Generic periodic-task runner replacing twisted's task.LoopingCall. Runs _func
# every _interval seconds. Unlike a bare LoopingCall, a raised exception is logged
# and the loop continues, so a transient error can't silently kill the timer.
async def run_periodic(_interval, _func, _name, *_args):
    try:
        while True:
            await asyncio.sleep(_interval)
            try:
                _func(*_args)
            except Exception:
                logger.error('(GLOBAL) Error in periodic task %s', _name, exc_info=True)
    except asyncio.CancelledError:
        raise

# Set up the TCP reporting server and its periodic config push. Must be called
# from within the running asyncio event loop (e.g. from async_main).
def config_reports(_config, _factory):
    logger.info('(REPORT) HBlink TCP reporting server configured')
    report_server = _factory(_config)
    loop = asyncio.get_event_loop()
    loop.create_task(report_server.start())
    loop.create_task(run_periodic(_config['REPORTS']['REPORT_INTERVAL'],
                                  report_server.periodic_push, '(REPORT) periodic push'))
    return report_server


# Shut ourselves down gracefully by disconnecting from servers and repeaters.
def hblink_handler(_signal, _frame):
    for system in systems:
        logger.info('(GLOBAL) SHUTDOWN: DE-REGISTER SYSTEM: %s', system)
        systems[system].dereg()

# Check a supplied ID against the ACL provided. Returns action (True|False) based
# on matching and the action specified. The ACL is the structure produced by
# config.acl_build: (action, singles_frozenset, range_starts, range_ends), where
# the ranges are sorted and disjoint so a single bisect locates any match.
def acl_check(_id, _acl):
    id = int_id(_id)
    action, singles, starts, ends = _acl
    if id in singles:
        return action
    i = bisect_right(starts, id) - 1
    if i >= 0 and id <= ends[i]:
        return action
    return not action


#************************************************
#    OPENBRIDGE CLASS
#************************************************

class OPENBRIDGE(asyncio.DatagramProtocol):
    def __init__(self, _name, _config, _report):
        # Define a few shortcuts to make the rest of the class more readable
        self._CONFIG = _config
        self._system = _name
        self._report = _report
        self._config = self._CONFIG['SYSTEMS'][self._system]
        self._laststrid = deque([], 20)

    def connection_made(self, transport):
        self.transport = transport

    def dereg(self):
        logger.info('(%s) is mode OPENBRIDGE. No De-Registration required, continuing shutdown', self._system)

    def send_system(self, _packet):
        if _packet[:4] == DMRD:
            # OpenBridge convention fills the DMRD "Repeater ID" field (bytes 11-14) with
            # THIS server's own NETWORK_ID. That field is not validated by the reference
            # implementation -- authentication is the HMAC (keyed by PASSPHRASE) plus the
            # source socket -- and it is used here only for logging/reporting. With
            # PRESERVE_SOURCE_PEER = True we leave the originating repeater/peer ID intact
            # so it propagates end-to-end instead of being replaced by our server ID.
            # Default False keeps the spec-conventional behavior.
            if not self._config['PRESERVE_SOURCE_PEER']:
                _packet = b''.join([_packet[:11], self._config['NETWORK_ID'], _packet[15:]])
            # OpenBridge DMRD has no BER/RSSI trailer: drop bytes 53-54 before the
            # HMAC goes on. The mirror of the padding in datagram_received.
            _packet = _packet[:53]
            _packet = b''.join([_packet, (hmac_new(self._config['PASSPHRASE'],_packet,sha1).digest())])
            self.transport.sendto(_packet, (self._config['TARGET_IP'], self._config['TARGET_PORT']))
        else:
            logger.error('(%s) OpenBridge system was asked to send non DMRD packet: %s', self._system, _packet)

    def dmrd_received(self, _peer_id, _rf_src, _dst_id, _seq, _slot, _call_type, _frame_type, _dtype_vseq, _stream_id, _data):
        """Override in a subclass to handle inbound DMRD frames."""

    def datagram_received(self, _packet, _sockaddr):
        if _packet[:4] == DMRD:    # DMRData -- encapsulated DMR data frame
            _data = _packet[:53]
            _hash = _packet[53:]
            _ckhs = hmac_new(self._config['PASSPHRASE'],_data,sha1).digest()

            if compare_digest(_hash, _ckhs) and _sockaddr == self._config['TARGET_SOCK']:
                # OpenBridge DMRD has no BER/RSSI trailer. Add it as 0x00/0x00 ("no
                # reading") so the frame is the 55-byte HBP form from here on and can
                # be forwarded to an HBP system unchanged; current DMRGateway drops
                # a 53-byte DMRD. send_system strips it again on the way out.
                _data = b''.join([_data, b'\x00\x00'])
                _peer_id = _data[11:15]
                _seq = _data[4]
                _rf_src = _data[5:8]
                _dst_id = _data[8:11]
                _bits = _data[15]
                _slot = 2 if (_bits & 0x80) else 1
                if _bits & 0x40:
                    _call_type = 'unit'
                elif (_bits & 0x23) == 0x23:
                    _call_type = 'vcsbk'
                else:
                    _call_type = 'group'
                _frame_type = (_bits & 0x30) >> 4
                _dtype_vseq = (_bits & 0xF) # data, 1=voice header, 2=voice terminator; voice, 0=burst A ... 5=burst F
                _stream_id = _data[16:20]

                # Sanity check for OpenBridge -- ALL traffic is carried on Slot 1, group
                # and unit alike, on every known implementation (BrandMeister, DMR+,
                # DMR Gateway, HBlink4). The slot bit is a wire convention on a trunk
                # that multiplexes streams by stream-id, so it carries no meaning;
                # which local timeslot a call lands on is decided by the receiver --
                # in HBlink3 that is the TS on the bridge's HBP member in rules.py.
                if _slot != 1:
                    logger.error('(%s) OpenBridge packet discarded because it was not received on slot 1. SID: %s, TGID %s', self._system, int_id(_rf_src), int_id(_dst_id))
                    return

                # ACL Processing. The peer ID on an OpenBridge frame is the far-side
                # network's, not the repeater the user keyed up -- unless that network
                # sends with PRESERVE_SOURCE_PEER -- so the subscriber ID is the field
                # that identifies the offender here. Log both and let the operator judge.
                def _drop(_acl):
                    if _stream_id not in self._laststrid:
                        logger.info('(%s) CALL DROPPED BY %s -- PEER: %s SUBSCRIBER: %s TGID: %s TS%s STREAM ID: %s',
                                    self._system, _acl, int_id(_peer_id), int_id(_rf_src),
                                    int_id(_dst_id), _slot, int_id(_stream_id))
                        self._laststrid.append(_stream_id)

                if self._CONFIG['GLOBAL']['USE_ACL']:
                    if not acl_check(_rf_src, self._CONFIG['GLOBAL']['SUB_ACL']):
                        return _drop('GLOBAL SUBSCRIBER ACL')
                    if _slot == 1 and not acl_check(_dst_id, self._CONFIG['GLOBAL']['TG1_ACL']):
                        return _drop('GLOBAL TS1 ACL')
                if self._config['USE_ACL']:
                    if not acl_check(_rf_src, self._config['SUB_ACL']):
                        return _drop('SYSTEM SUBSCRIBER ACL')
                    if not acl_check(_dst_id, self._config['TG1_ACL']):
                        return _drop('SYSTEM TS1 ACL')

                # Userland actions -- typically this is the function you subclass for an application
                self.dmrd_received(_peer_id, _rf_src, _dst_id, _seq, _slot, _call_type, _frame_type, _dtype_vseq, _stream_id, _data)
            elif _sockaddr != self._config['TARGET_SOCK']:
                logger.info('(%s) OpenBridge packet from unexpected source %s:%s (expected TARGET_IP:TARGET_PORT %s:%s), packet discarded', self._system, _sockaddr[0], _sockaddr[1], self._config['TARGET_SOCK'][0], self._config['TARGET_SOCK'][1])
            else:
                logger.info('(%s) OpenBridge HMAC failed (PASSPHRASE mismatch?), packet discarded - OPCODE: %s DATA: %s HMAC LENGTH: %s HMAC: %s', self._system, _packet[:4], repr(_packet[:53]), len(_packet[53:]), repr(_packet[53:]))


#************************************************
#     HB SERVER CLASS
#************************************************

class HBSYSTEM(asyncio.DatagramProtocol):
    def __init__(self, _name, _config, _report):
        # Define a few shortcuts to make the rest of the class more readable
        self._CONFIG = _config
        self._system = _name
        self._report = _report
        self._config = self._CONFIG['SYSTEMS'][self._system]
        self._laststrid = {1: b'', 2: b''}

        # Define shortcuts and generic function names based on the type of system we are
        if self._config['MODE'] == 'SERVER':
            self._repeaters = self._CONFIG['SYSTEMS'][self._system]['REPEATERS']
            self._reported_peers = set()   # peer ids last reported 'connected' to the dashboard
            self._ping_q = {}              # peer id -> [recv, missed, last_t]: decaying ping-quality state
            self._refused = {}             # (source IP, reason) -> when last logged; see _refuse
            self.send_system = self.send_repeaters
            self.maintenance_loop = self.server_maintenance_loop
            self.dereg = self.server_dereg
            # Chosen once here, so neither kind of system tests its login type per packet.
            if self._config.get('LOGIN', 'HBP') == 'DMRC':
                self.datagram_received = self.dmrc_server_datagram_received
                self._warn_dmrc_system()
            else:
                self.datagram_received = self.server_datagram_received

        elif self._config['MODE'] == 'OUTBOUND':
            self._stats = self._config['STATS']
            self.send_system = self.send_server
            self.maintenance_loop = self.outbound_maintenance_loop
            self.datagram_received = self.outbound_datagram_received
            self.dereg = self.outbound_dereg

        self._maintenance_task = None

    def connection_made(self, transport):
        self.transport = transport
        # Set up periodic loop for tracking pings from peers. Run every 'PING_TIME' seconds
        self._maintenance_task = asyncio.create_task(
            run_periodic(self._CONFIG['GLOBAL']['PING_TIME'], self.maintenance_loop,
                         '(%s) maintenance loop' % self._system))

    def connection_lost(self, exc):
        if self._maintenance_task:
            self._maintenance_task.cancel()

    # Aliased in __init__ to maintenance_loop if system is a server
    def server_maintenance_loop(self):
        logger.debug('(%s) Server maintenance loop started', self._system)
        remove_list = []
        for repeater in self._repeaters:
            _this_repeater = self._repeaters[repeater]
            # Check to see if any of the repeaters have been quiet (no ping) longer than allowed
            if _this_repeater['LAST_PING']+(self._CONFIG['GLOBAL']['PING_TIME']*self._CONFIG['GLOBAL']['MAX_MISSED']) < time():
                remove_list.append(repeater)
        for repeater in remove_list:
            logger.info('(%s) Repeater %s (%s) has timed out and is being removed', self._system, self._repeaters[repeater]['CALLSIGN'], self._repeaters[repeater]['RADIO_ID'])
            # Remove any timed out repeaters from the configuration
            del self._CONFIG['SYSTEMS'][self._system]['REPEATERS'][repeater]
        # Refresh the ping-loss quality figure for each connected repeater (it
        # rides the next config snapshot), and prune long-idle history.
        _now = time()
        for pid, r in self._repeaters.items():
            if r.get('CONNECTION') == 'YES':
                r['PING_LOSS'] = self._ping_loss_pct(pid, _now)
        # Prune history for repeaters with no pings left in the window (gone).
        for pid in list(self._ping_q):
            self._prune_pings(self._ping_q[pid]['ev'], _now)
            if not self._ping_q[pid]['ev']:
                del self._ping_q[pid]
        self.report_peer_deltas()

    # Emit granular 'peer' connected/disconnected events for any change since the
    # last sweep. Centralized reconciliation (diff of currently-connected peers
    # vs last reported) so it can't miss any of the scattered add/remove paths and
    # only emits on actual change -- never a full-state flood.
    def report_peer_deltas(self):
        if not self._report:
            return
        current = {pid for pid, r in self._repeaters.items() if r.get('CONNECTION') == 'YES'}
        for pid in current - self._reported_peers:
            self._report.send_peer(self._system, int_id(pid), 'connected',
                                   json_repeater(pid, self._repeaters[pid]))
        for pid in self._reported_peers - current:
            self._report.send_peer(self._system, int_id(pid), 'disconnected')
        self._reported_peers = current

    # Record one received ping and infer any pings lost since the previous one.
    # Keeps a sliding window of recent ping events -- (timestamp, pings_missed_just
    # before it) -- pruned to PING_LOSS_WINDOW minutes; _ping_loss_pct reads the
    # window. The expected interval is self-calibrated per repeater from the MEDIAN
    # of its first few gaps (robust to the odd short/long first interval), so a
    # repeater that simply pings less often is not mistaken for lossy, and loss is
    # only counted once the cadence is known.
    def _note_ping(self, _peer_id, _now, _prev):
        st = self._ping_q.get(_peer_id)
        if st is None:
            st = self._ping_q[_peer_id] = {'ev': deque(), 'base': 0.0, 'warm': []}
        gap = (_now - _prev) if _prev else 0.0
        missed = 0
        if st['base'] <= 0:                        # calibrating: no loss counted yet
            if gap > 0:
                st['warm'].append(gap)
                if len(st['warm']) >= PING_WARMUP:
                    st['base'] = sorted(st['warm'])[len(st['warm']) // 2]   # median
                    st['warm'] = None
        elif gap <= st['base'] * 1.5:
            st['base'] = 0.9 * st['base'] + 0.1 * gap   # normal ping: track cadence
        else:
            missed = round(gap / st['base']) - 1        # abnormal gap: pings lost in it
        st['ev'].append((_now, missed))
        self._prune_pings(st['ev'], _now)

    # Drop ping events older than the loss window.
    def _prune_pings(self, _ev, _now):
        cutoff = _now - self._CONFIG['GLOBAL']['PING_LOSS_WINDOW'] * 60
        while _ev and _ev[0][0] < cutoff:
            _ev.popleft()

    # Ping-loss percentage over the window: missed / (received + missed), where
    # received is one per event. 0 = clean, higher = lossier.
    def _ping_loss_pct(self, _peer_id, _now):
        st = self._ping_q.get(_peer_id)
        if not st:
            return 0
        self._prune_pings(st['ev'], _now)
        received = len(st['ev'])
        missed = sum(m for _, m in st['ev'])
        total = received + missed
        return round(100.0 * missed / total) if total > 0 else 0

    # Aliased in __init__ to maintenance_loop if system is an outbound client
    def outbound_maintenance_loop(self):
        logger.debug('(%s) Outbound maintenance loop started', self._system)
        if self._stats['PING_OUTSTANDING']:
            self._stats['NUM_OUTSTANDING'] += 1
        # If we're not connected, zero out the stats and send a login request RPTL
        if self._stats['CONNECTION'] != 'YES' or self._stats['NUM_OUTSTANDING'] >= self._CONFIG['GLOBAL']['MAX_MISSED']:
            self._stats['PINGS_SENT'] = 0
            self._stats['PINGS_ACKD'] = 0
            self._stats['NUM_OUTSTANDING'] = 0
            self._stats['PING_OUTSTANDING'] = False
            self._stats['CONNECTION'] = 'RPTL_SENT'
            self.send_server(b''.join([RPTL, self._config['RADIO_ID']]))
            logger.info('(%s) Sending login request to server %s:%s', self._system, self._config['SERVER_IP'], self._config['SERVER_PORT'])
        # If we are connected, send a ping to the server and increment the counter
        if self._stats['CONNECTION'] == 'YES':
            self.send_server(b''.join([RPTPING, self._config['RADIO_ID']]))
            logger.debug('(%s) RPTPING Sent to Server. Total Sent: %s, Total Missed: %s, Currently Outstanding: %s', self._system, self._stats['PINGS_SENT'], self._stats['PINGS_SENT'] - self._stats['PINGS_ACKD'], self._stats['NUM_OUTSTANDING'])
            self._stats['PINGS_SENT'] += 1
            self._stats['PING_OUTSTANDING'] = True

    def send_repeaters(self, _packet):
        for _repeater in self._repeaters:
            self.send_repeater(_repeater, _packet)

    def send_repeater(self, _repeater, _packet):
        if _packet[:4] == DMRD:
            _packet = b''.join([_packet[:11], _repeater, _packet[15:]])
        self.transport.sendto(_packet, self._repeaters[_repeater]['SOCKADDR'])

    # Whether this system can currently deliver bridged call traffic. An OUTBOUND
    # client can only forward to its upstream server once it has finished logging
    # in; servers and OpenBridges are always ready (their own send paths fan out
    # to whatever is actually connected). Used by the router to skip dead targets.
    def egress_ready(self):
        if self._config['MODE'] == 'OUTBOUND':
            return self._stats['CONNECTION'] == 'YES'
        return True

    def send_server(self, _packet):
        if _packet[:4] == DMRD:
            # Don't push call traffic to the upstream server until we're logged
            # in -- it would only be dropped. Login/keepalive packets still flow.
            if self._stats['CONNECTION'] != 'YES':
                return
            _packet = b''.join([_packet[:11], self._config['RADIO_ID'], _packet[15:]])
        self.transport.sendto(_packet, self._config['SERVER_SOCKADDR'])

    # --- XLX reflector module linking ---------------------------------------
    #
    # An XLX reflector selects its module (room) with an in-band private call to
    # 4000+module on TS2 -- there is no field for it in the login handshake and no
    # acknowledgement of any kind. The call is 5 DMRD frames sharing one stream ID:
    # 3x VOICE_LC_HEADER then 2x TERMINATOR_WITH_LC.
    #
    # xlxd validates each frame at cdmrmmdvmprotocol.cpp:636-655 and silently drops
    # anything failing: the packet must be exactly 55 bytes, DATA_SYNC frame type,
    # TS2, slot type VOICE_LC_HEADER, and carry a real DMR data sync pattern. Only
    # the header frames are parsed for the link command (the terminators have slot
    # type 2 and are ignored); they are sent to frame the call correctly.
    #
    # xlxd reads the destination from the DMRD header and never decodes the LC (its
    # BPTC decode is commented out), but we build the LC honestly from the same
    # src/dst so the packet is not self-contradictory.
    def send_xlx_link(self, _dst_id):
        _src_id = int_id(self._config['RADIO_ID'])
        _cc = int(self._config['COLORCODE'])
        _stream_id = bytes([randint(0, 255) for _ in range(4)])
        _lc = b''.join([LC_OPT_U, _dst_id.to_bytes(3, 'big'), _src_id.to_bytes(3, 'big')])

        for _seq in range(5):
            _term = _seq >= 3
            _payload = bptc.encode_terminator_lc(_lc) if _term else bptc.encode_header_lc(_lc)
            _st = xlx_slot_type(_cc, 2 if _term else 1)
            # 33-byte burst: info | slot type | sync | slot type | info
            _burst = _payload[0:98] + _st[0:10] + BS_DATA_SYNC + _st[10:20] + _payload[98:196]
            # TS2 | private call | DATA_SYNC | slot type
            _bits = 0x80 | 0x40 | 0x20 | (0x02 if _term else 0x01)
            self.send_server(b''.join([
                DMRD,
                _seq.to_bytes(1, 'big'),
                _src_id.to_bytes(3, 'big'),
                _dst_id.to_bytes(3, 'big'),
                self._config['RADIO_ID'],
                _bits.to_bytes(1, 'big'),
                _stream_id,
                _burst.tobytes(),
                b'\x00\x00',            # xlxd requires exactly 55 bytes
            ]))

    # Bind this connection to its configured XLX module. Sent on every transition
    # into CONNECTION == 'YES', because the binding is per-session state on xlxd and
    # is lost on any re-login.
    #
    # The unlink is not optional. While a client already holds a module, xlxd
    # discards a link naming a different one and rewrites the header to the module
    # already held (cdmrmmdvmprotocol.cpp:297-325) -- so on any reconnect where the
    # old binding survives, link-only would silently leave us in the previous room.
    def xlx_link_module(self):
        if not self._config.get('XLX_MODULE'):
            return
        _module = self._config['XLX_MODULE']
        _dst_id = XLX_TG_BASE + (ord(_module) - ord('A')) + 1
        self.send_xlx_link(XLX_UNLINK)
        self.send_xlx_link(_dst_id)
        # This log line is the only evidence the link was attempted: xlxd never
        # acknowledges it and no frame on the wire identifies the module.
        logger.info('(%s) XLX module link sent: unlink then module %s (TG %s) -- no acknowledgement '
                    'exists, confirm on the reflector dashboard', self._system, _module, _dst_id)

    def dmrd_received(self, _peer_id, _rf_src, _dst_id, _seq, _slot, _call_type, _frame_type, _dtype_vseq, _stream_id, _data):
        """Override in a subclass to handle inbound DMRD frames."""

    # Apply GLOBAL then SYSTEM ACLs to an inbound DMRD frame. Returns True if the
    # call must be dropped (logging each dropped stream only once per slot), else False.
    # Used by both the server and outbound receive paths, which share identical ACL logic.
    def dmrd_acl_check(self, _peer_id, _rf_src, _dst_id, _slot, _stream_id):
        # Every drop line carries the whole identity of the frame -- peer, subscriber,
        # TGID, slot -- and not just the one field the ACL matched on: the operator
        # reading the log has to know which repeater and which radio to go talk to.
        def _drop(_acl):
            if self._laststrid[_slot] != _stream_id:
                logger.info('(%s) CALL DROPPED BY %s -- PEER: %s SUBSCRIBER: %s TGID: %s TS%s STREAM ID: %s',
                            self._system, _acl, int_id(_peer_id), int_id(_rf_src),
                            int_id(_dst_id), _slot, int_id(_stream_id))
                self._laststrid[_slot] = _stream_id
            return True

        if self._CONFIG['GLOBAL']['USE_ACL']:
            if not acl_check(_rf_src, self._CONFIG['GLOBAL']['SUB_ACL']):
                return _drop('GLOBAL SUBSCRIBER ACL')
            if _slot == 1 and not acl_check(_dst_id, self._CONFIG['GLOBAL']['TG1_ACL']):
                return _drop('GLOBAL TS1 ACL')
            if _slot == 2 and not acl_check(_dst_id, self._CONFIG['GLOBAL']['TG2_ACL']):
                return _drop('GLOBAL TS2 ACL')
        if self._config['USE_ACL']:
            if not acl_check(_rf_src, self._config['SUB_ACL']):
                return _drop('SYSTEM SUBSCRIBER ACL')
            if _slot == 1 and not acl_check(_dst_id, self._config['TG1_ACL']):
                return _drop('SYSTEM TS1 ACL')
            if _slot == 2 and not acl_check(_dst_id, self._config['TG2_ACL']):
                return _drop('SYSTEM TS2 ACL')
        return False

    def server_dereg(self):
        for _repeater in self._repeaters:
            self.send_repeater(_repeater, MSTCL + _repeater)
            logger.info('(%s) De-Registration sent to Repeater: %s (%s)', self._system, self._repeaters[_repeater]['CALLSIGN'], self._repeaters[_repeater]['RADIO_ID'])

    def outbound_dereg(self):
        self.send_server(RPTCL + self._config['RADIO_ID'])
        logger.info('(%s) De-Registration sent to Server: %s:%s', self._system, self._config['SERVER_SOCKADDR'][0], self._config['SERVER_SOCKADDR'][1])

    # Aliased in __init__ to datagram_received if system is a server
    def server_datagram_received(self, _data, _sockaddr):
        # Extract the command, which is various length, all but one 4 significant characters -- RPTCL
        _command = _data[:4]

        if _command == DMRD:    # DMRData -- encapsulated DMR data frame
            _peer_id = _data[11:15]
            if _peer_id in self._repeaters \
                        and self._repeaters[_peer_id]['CONNECTION'] == 'YES' \
                        and self._repeaters[_peer_id]['SOCKADDR'] == _sockaddr:
                _seq = _data[4]
                _rf_src = _data[5:8]
                _dst_id = _data[8:11]
                _bits = _data[15]
                _slot = 2 if (_bits & 0x80) else 1
                if _bits & 0x40:
                    _call_type = 'unit'
                elif (_bits & 0x23) == 0x23:
                    _call_type = 'vcsbk'
                else:
                    _call_type = 'group'
                _frame_type = (_bits & 0x30) >> 4
                _dtype_vseq = (_bits & 0xF) # data, 1=voice header, 2=voice terminator; voice, 0=burst A ... 5=burst F
                _stream_id = _data[16:20]
                # ACL Processing
                if self.dmrd_acl_check(_peer_id, _rf_src, _dst_id, _slot, _stream_id):
                    return

                # The basic purpose of a server is to repeat to the repeaters
                if self._config['REPEAT'] == True:
                    pkt = [_data[:11], '', _data[15:]]
                    for _repeater in self._repeaters:
                        if _repeater != _peer_id:
                            pkt[1] = _repeater
                            self.transport.sendto(b''.join(pkt), self._repeaters[_repeater]['SOCKADDR'])


                # Userland actions -- typically this is the function you subclass for an application
                self.dmrd_received(_peer_id, _rf_src, _dst_id, _seq, _slot, _call_type, _frame_type, _dtype_vseq, _stream_id, _data)

        elif _command == RPTL:    # RPTLogin -- a repeater wants to login
            _peer_id = _data[4:8]
            # Check to see if we've reached the maximum number of allowed repeaters
            if len(self._repeaters) < self._config['MAX_REPEATERS']:
                # Check for valid Radio ID
                if acl_check(_peer_id, self._CONFIG['GLOBAL']['REG_ACL']) and acl_check(_peer_id, self._config['REG_ACL']):
                    # Build the configuration data structure for the repeater
                    self._repeaters.update({_peer_id: {
                        'CONNECTION': 'RPTL-RECEIVED',
                        'CONNECTED': time(),
                        'PINGS_RECEIVED': 0,
                        'LAST_PING': time(),
                        'SOCKADDR': _sockaddr,
                        'IP': _sockaddr[0],
                        'PORT': _sockaddr[1],
                        'SALT': randint(0,0xFFFFFFFF),
                        'RADIO_ID': str(int(ahex(_peer_id), 16)),
                        'CALLSIGN': '',
                        'RX_FREQ': '',
                        'TX_FREQ': '',
                        'TX_POWER': '',
                        'COLORCODE': '',
                        'LATITUDE': '',
                        'LONGITUDE': '',
                        'HEIGHT': '',
                        'LOCATION': '',
                        'DESCRIPTION': '',
                        'SLOTS': '',
                        'URL': '',
                        'SOFTWARE_ID': '',
                        'PACKAGE_ID': '',
                    }})
                    logger.info('(%s) Repeater Logging in with Radio ID: %s, %s:%s', self._system, int_id(_peer_id), _sockaddr[0], _sockaddr[1])
                    _salt_str = bytes_4(self._repeaters[_peer_id]['SALT'])
                    self.send_repeater(_peer_id, b''.join([RPTACK, _salt_str]))
                    self._repeaters[_peer_id]['CONNECTION'] = 'CHALLENGE_SENT'
                    logger.info('(%s) Sent Challenge Response to %s for login: %s', self._system, int_id(_peer_id), self._repeaters[_peer_id]['SALT'])
                else:
                    self.transport.sendto(b''.join([MSTNAK, _peer_id]), _sockaddr)
                    logger.warning('(%s) Invalid Login from %s Radio ID: %s Denied by Registation ACL', self._system, _sockaddr[0], int_id(_peer_id))
            else:
                self.transport.sendto(b''.join([MSTNAK, _peer_id]), _sockaddr)
                logger.warning('(%s) Registration denied from Radio ID: %s Maximum number of repeaters exceeded', self._system, int_id(_peer_id))

        elif _command == RPTK:    # Repeater has answered our login challenge
            _peer_id = _data[4:8]
            if _peer_id in self._repeaters \
                        and self._repeaters[_peer_id]['CONNECTION'] == 'CHALLENGE_SENT' \
                        and self._repeaters[_peer_id]['SOCKADDR'] == _sockaddr:
                _this_repeater = self._repeaters[_peer_id]
                _this_repeater['LAST_PING'] = time()
                _sent_hash = _data[8:]
                _salt_str = bytes_4(_this_repeater['SALT'])
                _calc_hash = bhex(sha256(_salt_str+self._config['PASSPHRASE']).hexdigest())
                if _sent_hash == _calc_hash:
                    _this_repeater['CONNECTION'] = 'WAITING_CONFIG'
                    self.send_repeater(_peer_id, b''.join([RPTACK, _peer_id]))
                    logger.info('(%s) Repeater %s has completed the login exchange successfully', self._system, _this_repeater['RADIO_ID'])
                else:
                    logger.info('(%s) Repeater %s has FAILED the login exchange successfully', self._system, _this_repeater['RADIO_ID'])
                    self.transport.sendto(b''.join([MSTNAK, _peer_id]), _sockaddr)
                    del self._repeaters[_peer_id]
            else:
                self.transport.sendto(b''.join([MSTNAK, _peer_id]), _sockaddr)
                logger.warning('(%s) Login challenge from Radio ID that has not logged in: %s', self._system, int_id(_peer_id))

        elif _command == RPTC:    # Repeater is sending it's configuraiton OR disconnecting
            if _data[:5] == RPTCL:    # Disconnect command
                _peer_id = _data[5:9]
                if _peer_id in self._repeaters \
                            and self._repeaters[_peer_id]['CONNECTION'] == 'YES' \
                            and self._repeaters[_peer_id]['SOCKADDR'] == _sockaddr:
                    logger.info('(%s) Repeater is closing down: %s (%s)', self._system, self._repeaters[_peer_id]['CALLSIGN'], int_id(_peer_id))
                    self.transport.sendto(b''.join([MSTNAK, _peer_id]), _sockaddr)
                    del self._repeaters[_peer_id]

            else:
                _peer_id = _data[4:8]      # Configure Command
                if _peer_id in self._repeaters \
                            and self._repeaters[_peer_id]['CONNECTION'] == 'WAITING_CONFIG' \
                            and self._repeaters[_peer_id]['SOCKADDR'] == _sockaddr:
                    _this_repeater = self._repeaters[_peer_id]
                    _this_repeater['CONNECTION'] = 'YES'
                    _this_repeater['CONNECTED'] = time()
                    _this_repeater['LAST_PING'] = time()
                    _this_repeater['CALLSIGN'] = _data[8:16]
                    _this_repeater['RX_FREQ'] = _data[16:25]
                    _this_repeater['TX_FREQ'] =  _data[25:34]
                    _this_repeater['TX_POWER'] = _data[34:36]
                    _this_repeater['COLORCODE'] = _data[36:38]
                    _this_repeater['LATITUDE'] = _data[38:46]
                    _this_repeater['LONGITUDE'] = _data[46:55]
                    _this_repeater['HEIGHT'] = _data[55:58]
                    _this_repeater['LOCATION'] = _data[58:78]
                    _this_repeater['DESCRIPTION'] = _data[78:97]
                    _this_repeater['SLOTS'] = _data[97:98]
                    _this_repeater['URL'] = _data[98:222]
                    _this_repeater['SOFTWARE_ID'] = _data[222:262]
                    _this_repeater['PACKAGE_ID'] = _data[262:302]

                    self.send_repeater(_peer_id, b''.join([RPTACK, _peer_id]))
                    logger.info('(%s) Repeater %s (%s) has sent repeater configuration', self._system, _this_repeater['CALLSIGN'], _this_repeater['RADIO_ID'])
                    self.report_peer_deltas()   # report the new peer immediately, not at the next sweep
                else:
                    self.transport.sendto(b''.join([MSTNAK, _peer_id]), _sockaddr)
                    logger.warning('(%s) Repeater info from Radio ID that has not logged in: %s', self._system, int_id(_peer_id))

        elif _command == DMRC:
            # MMDVMHost's DMRGateway link (Type=Gateway), sent here in place of an HBP
            # login. It carries no password, so only a LOGIN: DMRC system takes it.
            self._refuse(_sockaddr, 'DMRC packet (MMDVMHost Type=Gateway, no password) from %s:%s Radio ID: %s refused: this system is LOGIN: HBP. '
                         'Use DMRGateway, or MMDVMHost Type=Direct with the PASSPHRASE (LOGIN: DMRC is possible but discouraged; see CONFIGURING.md)',
                         _sockaddr[0], _sockaddr[1], int_id(_data[4:8]))

        elif _command == RPTP:    # RPTPing -- repeater is pinging us
                _peer_id = _data[7:11]
                if _peer_id in self._repeaters \
                            and self._repeaters[_peer_id]['CONNECTION'] == "YES" \
                            and self._repeaters[_peer_id]['SOCKADDR'] == _sockaddr:
                    _now = time()
                    self._note_ping(_peer_id, _now, self._repeaters[_peer_id]['LAST_PING'])
                    self._repeaters[_peer_id]['PINGS_RECEIVED'] += 1
                    self._repeaters[_peer_id]['LAST_PING'] = _now
                    self.send_repeater(_peer_id, b''.join([MSTPONG, _peer_id]))
                    logger.debug('(%s) Received and answered RPTPING from repeater %s (%s)', self._system, self._repeaters[_peer_id]['CALLSIGN'], int_id(_peer_id))
                else:
                    self.transport.sendto(b''.join([MSTNAK, _peer_id]), _sockaddr)
                    logger.warning('(%s) Ping from Radio ID that is not logged in: %s', self._system, int_id(_peer_id))

        elif _command == RPTO:
            _peer_id = _data[4:8]
            if _peer_id in self._repeaters \
                        and self._repeaters[_peer_id]['CONNECTION'] == 'YES' \
                        and self._repeaters[_peer_id]['SOCKADDR'] == _sockaddr:
                logger.info('(%s) Repeater %s (%s) has sent options: %s', self._system, self._repeaters[_peer_id]['CALLSIGN'], int_id(_peer_id), _data[8:])
                self.transport.sendto(b''.join([RPTACK, _peer_id]), _sockaddr)

        elif _command == DMRA:
            _peer_id = _data[4:8]
            if _peer_id in self._repeaters \
                        and self._repeaters[_peer_id]['CONNECTION'] == 'YES' \
                        and self._repeaters[_peer_id]['SOCKADDR'] == _sockaddr:
                _rf_src = _data[8:11]
                logger.info('(%s) Recieved DMR Talker Alias from repeater %s, subscriber %s', self._system, self._repeaters[_peer_id]['CALLSIGN'], int_id(_rf_src))

        elif _command == DMRP:
            self._refuse(_sockaddr, 'DMRP packet from %s:%s refused: MMDVMHost (Type=Gateway) expects a DMRGateway here, not an HBP server. '
                         'Use DMRGateway', _sockaddr[0], _sockaddr[1])

        else:
            logger.error('(%s) Unrecognized command. Raw HBP PDU: %s', self._system, ahex(_data))

    # Aliased in __init__ to datagram_received if system is a LOGIN: DMRC server.
    #
    # MMDVMHost's DMRGateway link (Type=Gateway) pointed at us in place of a DMRGateway.
    # There is no login: from start-up MMDVMHost sends DMRD, and every 10 s a DMRC
    # packet with its ID and config, which is also its only keepalive. It sends no
    # RPTPING and ignores everything we send it but DMRD, MSTNAK included, so refusals
    # are logged here and not answered. Its DMRA and DMRG (talker alias, position)
    # carry no repeater ID and are not used. HBP login packets are refused: a system
    # is HBP or DMRC, never both, so password logins never share a system with these.
    def dmrc_server_datagram_received(self, _data, _sockaddr):
        _command = _data[:4]
        if _command == DMRD:
            self.server_datagram_received(_data, _sockaddr)
        elif _command == DMRC:
            self._dmrc_received(_data, _sockaddr)
        elif _command == DMRA or _command == DMRG:
            pass
        elif _command == DMRP:
            self._refuse(_sockaddr, 'DMRP packet from %s:%s refused: MMDVMHost from 2026-07 on sends DMRP, which carries no repeater ID, '
                         'in place of DMRC, and cannot log in here. Use DMRGateway', _sockaddr[0], _sockaddr[1])
        else:
            if _command == RPTL:
                self.transport.sendto(b''.join([MSTNAK, _data[4:8]]), _sockaddr)
            self._refuse(_sockaddr, 'HBP packet from %s:%s refused: this system is LOGIN: DMRC and takes only MMDVMHost DMRC logins. Raw PDU: %s',
                         _sockaddr[0], _sockaddr[1], ahex(_data[:12]))

    def _dmrc_received(self, _data, _sockaddr):
        _peer_id = _data[4:8]
        if len(_data) < DMRC_LEN:
            self._refuse(_sockaddr, 'DMRC packet of %s bytes from %s:%s refused: expected %s', len(_data), _sockaddr[0], _sockaddr[1], DMRC_LEN)
            return
        if not (acl_check(_peer_id, self._CONFIG['GLOBAL']['REG_ACL']) and acl_check(_peer_id, self._config['REG_ACL'])):
            self._refuse(_sockaddr, 'DMRC login from %s:%s Radio ID: %s denied by registration ACL', _sockaddr[0], _sockaddr[1], int_id(_peer_id))
            return

        _this_repeater = self._repeaters.get(_peer_id)
        if _this_repeater is not None:
            # A re-send from a registered repeater: its keepalive.
            if _this_repeater['SOCKADDR'] != _sockaddr:
                if _this_repeater['IP'] != _sockaddr[0]:
                    # Anyone can send a DMRC with any ID, so a new IP address does not
                    # take a repeater over. A repeater that has really moved logs in
                    # again from its new address once the old registration times out.
                    self._refuse(_sockaddr, 'DMRC from %s:%s for repeater %s (%s), registered from %s, ignored. If it has moved, '
                                 'it logs in again from the new address when the old one times out', _sockaddr[0], _sockaddr[1],
                                 _this_repeater['CALLSIGN'], int_id(_peer_id), _this_repeater['IP'])
                    return
                # Same address, new port: its NAT mapping moved. Follow it, or our
                # traffic goes to the old port.
                logger.info('(%s) DMRC repeater %s (%s) moved from port %s to %s', self._system,
                            _this_repeater['CALLSIGN'], int_id(_peer_id), _this_repeater['PORT'], _sockaddr[1])
                _this_repeater.update({'SOCKADDR': _sockaddr, 'PORT': _sockaddr[1]})
            _now = time()
            self._note_ping(_peer_id, _now, _this_repeater['LAST_PING'])
            _this_repeater['PINGS_RECEIVED'] += 1
            _this_repeater['LAST_PING'] = _now
            logger.debug('(%s) Received DMRC keepalive from repeater %s (%s)', self._system, _this_repeater['CALLSIGN'], int_id(_peer_id))
            return

        if len(self._repeaters) >= self._config['MAX_REPEATERS']:
            self._refuse(_sockaddr, 'DMRC login from %s:%s Radio ID: %s denied: maximum number of repeaters reached', _sockaddr[0], _sockaddr[1], int_id(_peer_id))
            return

        _now = time()
        self._repeaters[_peer_id] = {
            'CONNECTION': 'YES',
            'CONNECTED': _now,
            'PINGS_RECEIVED': 0,
            'LAST_PING': _now,
            'SOCKADDR': _sockaddr,
            'IP': _sockaddr[0],
            'PORT': _sockaddr[1],
            'SALT': 0,
            'RADIO_ID': str(int(ahex(_peer_id), 16)),
            'CALLSIGN': _data[8:16],
            'RX_FREQ': _data[16:25],
            'TX_FREQ': _data[25:34],
            'TX_POWER': _data[34:36],
            'COLORCODE': _data[36:38],
            'LATITUDE': b'',
            'LONGITUDE': b'',
            'HEIGHT': b'',
            'LOCATION': b'',
            'DESCRIPTION': '',
            'SLOTS': _data[38:39],
            'URL': b'',
            'SOFTWARE_ID': _data[39:79],
            'PACKAGE_ID': _data[79:119],
        }
        logger.info('(%s) DMRC login (no password) from repeater %s (%s) at %s:%s', self._system,
                    _data[8:16], int_id(_peer_id), _sockaddr[0], _sockaddr[1])
        logger.debug('(%s) DMRC PDU: %s', self._system, ahex(_data))
        self.report_peer_deltas()   # report the new peer immediately, as RPTC does

    # Log a refusal that its sender will repeat, at most once per source IP and reason
    # every REFUSE_LOG_INTERVAL seconds. _msg is a constant format string, and is the reason.
    def _refuse(self, _sockaddr, _msg, *_args):
        _key = (_sockaddr[0], _msg)
        _now = time()
        if _now - self._refused.get(_key, 0) < REFUSE_LOG_INTERVAL:
            return
        if len(self._refused) >= REFUSE_LOG_MAX:
            self._refused.clear()
        self._refused[_key] = _now
        logger.warning('(%s) ' + _msg + ' (repeats from this address not logged for %s min)',
                       self._system, *_args, REFUSE_LOG_INTERVAL // 60)

    def _warn_dmrc_system(self):
        logger.warning('(%s) LOGIN: DMRC. Repeaters log in to this system with no password and no challenge, '
                       'so anyone who can send a packet with a spoofed source address can register an ID and send '
                       'traffic. PASSPHRASE is not used. This is discouraged; see CONFIGURING.md', self._system)
        if not (config.reg_acl_names_peers(self._CONFIG['GLOBAL']['REG_ACL'])
                or config.reg_acl_names_peers(self._config['REG_ACL'])):
            logger.warning('(%s) *** LOGIN: DMRC WITH AN OPEN REG_ACL. Neither this system\'s REG_ACL nor the GLOBAL '
                           'one is a PERMIT list of radio IDs, so ANYONE ON THE INTERNET CAN REGISTER ON THIS SYSTEM '
                           'AND SEND TRAFFIC. Set REG_ACL: PERMIT:<your repeater IDs> ***', self._system)

    # Aliased in __init__ to datagram_received if system is an outbound client
    def outbound_datagram_received(self, _data, _sockaddr):
        # Validate that we receveived this packet from the server - security check!
        if self._config['SERVER_SOCKADDR'] == _sockaddr:
            # Extract the command, which is various length, but only 4 significant characters
            _command = _data[:4]
            if   _command == DMRD:    # DMRData -- encapsulated DMR data frame

                _peer_id = _data[11:15]
                if self._config['LOOSE'] or _peer_id == self._config['RADIO_ID']: # Validate the Radio_ID unless using loose validation
                    _seq = _data[4:5]
                    _rf_src = _data[5:8]
                    _dst_id = _data[8:11]
                    _bits = _data[15]
                    _slot = 2 if (_bits & 0x80) else 1
                    if _bits & 0x40:
                        _call_type = 'unit'
                    elif (_bits & 0x23) == 0x23:
                        _call_type = 'vcsbk'
                    else:
                        _call_type = 'group'
                    _frame_type = (_bits & 0x30) >> 4
                    _dtype_vseq = (_bits & 0xF) # data, 1=voice header, 2=voice terminator; voice, 0=burst A ... 5=burst F
                    _stream_id = _data[16:20]

                    # ACL Processing
                    if self.dmrd_acl_check(_peer_id, _rf_src, _dst_id, _slot, _stream_id):
                        return


                    # Userland actions -- typically this is the function you subclass for an application
                    self.dmrd_received(_peer_id, _rf_src, _dst_id, _seq, _slot, _call_type, _frame_type, _dtype_vseq, _stream_id, _data)

            elif _command == MSTN:    # Actually MSTNAK -- a NACK from the server
                _peer_id = _data[6:10]
                if self._config['LOOSE'] or _peer_id == self._config['RADIO_ID']: # Validate the Radio_ID unless using loose validation
                    logger.warning('(%s) MSTNAK Received. Resetting connection to the Server.', self._system)
                    self._stats['CONNECTION'] = 'NO' # Disconnect ourselves and re-register
                    self._stats['CONNECTED'] = time()

            elif _command == RPTA:    # Actually RPTACK -- an ACK from the server
                # Depending on the state, an RPTACK means different things, in each clause, we check and/or set the state
                if self._stats['CONNECTION'] == 'RPTL_SENT': # If we've sent a login request...
                    _login_int32 = _data[6:10]
                    logger.info('(%s) Repeater Login ACK Received with 32bit ID: %s', self._system, int_id(_login_int32))
                    _pass_hash = sha256(b''.join([_login_int32, self._config['PASSPHRASE']])).hexdigest()
                    _pass_hash = bhex(_pass_hash)
                    self.send_server(b''.join([RPTK, self._config['RADIO_ID'], _pass_hash]))
                    self._stats['CONNECTION'] = 'AUTHENTICATED'

                elif self._stats['CONNECTION'] == 'AUTHENTICATED': # If we've sent the login challenge...
                    _peer_id = _data[6:10]
                    if self._config['LOOSE'] or _peer_id == self._config['RADIO_ID']: # Validate the Radio_ID unless using loose validation
                        logger.info('(%s) Repeater Authentication Accepted', self._system)
                        _config_packet =  b''.join([\
                                              self._config['RADIO_ID'],\
                                              self._config['CALLSIGN'],\
                                              self._config['RX_FREQ'],\
                                              self._config['TX_FREQ'],\
                                              self._config['TX_POWER'],\
                                              self._config['COLORCODE'],\
                                              self._config['LATITUDE'],\
                                              self._config['LONGITUDE'],\
                                              self._config['HEIGHT'],\
                                              self._config['LOCATION'],\
                                              self._config['DESCRIPTION'],\
                                              self._config['SLOTS'],\
                                              self._config['URL'],\
                                              self._config['SOFTWARE_ID'],\
                                              self._config['PACKAGE_ID']\
                                          ])

                        self.send_server(b''.join([RPTC, _config_packet]))
                        self._stats['CONNECTION'] = 'CONFIG-SENT'
                        logger.info('(%s) Repeater Configuration Sent', self._system)
                    else:
                        self._stats['CONNECTION'] = 'NO'
                        logger.error('(%s) Server ACK Contained wrong ID - Connection Reset', self._system)

                elif self._stats['CONNECTION'] == 'CONFIG-SENT': # If we've sent out configuration to the server
                    _peer_id = _data[6:10]
                    if self._config['LOOSE'] or _peer_id == self._config['RADIO_ID']: # Validate the Radio_ID unless using loose validation
                        logger.info('(%s) Repeater Configuration Accepted', self._system)
                        if self._config['OPTIONS']:
                            self.send_server(b''.join([RPTO, self._config['RADIO_ID'], self._config['OPTIONS']]))
                            self._stats['CONNECTION'] = 'OPTIONS-SENT'
                            logger.info('(%s) Sent options: (%s)', self._system, self._config['OPTIONS'])
                        else:
                            self._stats['CONNECTION'] = 'YES'
                            self._stats['CONNECTED'] = time()
                            logger.info('(%s) Connection to Server Completed', self._system)
                            # Must follow the flag: send_server drops DMRD unless 'YES'
                            self.xlx_link_module()

                    else:
                        self._stats['CONNECTION'] = 'NO'
                        logger.error('(%s) Server ACK Contained wrong ID - Connection Reset', self._system)

                elif self._stats['CONNECTION'] == 'OPTIONS-SENT': # If we've sent out options to the server
                    _peer_id = _data[6:10]
                    if self._config['LOOSE'] or _peer_id == self._config['RADIO_ID']: # Validate the Radio_ID unless using loose validation
                        logger.info('(%s) Repeater Options Accepted', self._system)
                        self._stats['CONNECTION'] = 'YES'
                        self._stats['CONNECTED'] = time()
                        logger.info('(%s) Connection to Server Completed with options', self._system)
                        # Second link site: an XLX system may also carry OPTIONS, and
                        # this path bypasses the one above entirely.
                        self.xlx_link_module()
                    else:
                        self._stats['CONNECTION'] = 'NO'
                        logger.error('(%s) Server ACK Contained wrong ID - Connection Reset', self._system)

            elif _data.startswith(RPTSBKN):
                # Site beacon requests are for RF repeaters. A bridge has no RF
                # transmitter and must not count this as a keepalive response.
                if len(_data) != 11 or _data[7:] != self._config['RADIO_ID']:
                    logger.warning('(%s) Ignoring RPTSBKN with invalid length or radio ID', self._system)
                    return
                logger.debug('(%s) Received RPTSBKN site beacon request', self._system)

            elif _command == MSTP:    # Actually MSTPONG -- a reply to RPTPING (sent by outbound client)
                _peer_id = _data[7:11]
                if self._config['LOOSE'] or _peer_id == self._config['RADIO_ID']: # Validate the Radio_ID unless using loose validation
                    self._stats['PING_OUTSTANDING'] = False
                    self._stats['NUM_OUTSTANDING'] = 0
                    self._stats['PINGS_ACKD'] += 1

                    logger.debug('(%s) MSTPONG Received. Pongs Since Connected: %s', self._system, self._stats['PINGS_ACKD'])

            elif _command == MSTC:    # Actually MSTCL -- notify us the server is closing down
                _peer_id = _data[5:9]
                if self._config['LOOSE'] or _peer_id == self._config['RADIO_ID']: # Validate the Radio_ID unless using loose validation
                    self._stats['CONNECTION'] = 'NO'
                    logger.info('(%s) MSTCL Recieved', self._system)

            else:
                logger.error('(%s) Received an invalid command in packet: %s', self._system, ahex(_data))

#
# Socket-based reporting section
#
# Async TCP server that pushes NDJSON events to connected dashboard clients.
# Wire format: one json.dumps() object per line ('\n'-terminated).
# A consumer connects and receives a full state snapshot immediately,
# then a live stream of incremental events.


# Decode a bytes config field to a stripped str; pass through non-bytes.
#
# Strips NUL as well as whitespace: str.strip() takes whitespace only, and a
# client that NUL-pads the RPTC blob would otherwise reach consumers as
# "W0UK\u0000\u0000\u0000\u0000" in the JSON, or raise in float() on a
# latitude. Log lines keep the raw bytes, where such a client stays visible.
def _s(_v):
    return _v.decode('utf-8', errors='ignore').strip('\x00').strip() if isinstance(_v, (bytes, bytearray)) else _v


# JSON-serializable view of a single connected repeater. Shared by the full
# config snapshot and the granular 'peer' event so both carry identical fields.
def json_repeater(_pid, _p):
    return {
        'RADIO_ID':   int_id(_pid),
        'CALLSIGN':   _s(_p.get('CALLSIGN', '')),
        'LOCATION':   _s(_p.get('LOCATION', '')),
        'IP':         _p.get('IP', ''),
        'PORT':       _p.get('PORT', ''),
        'CONNECTED':  _p.get('CONNECTED', 0),
        'CONNECTION': _p.get('CONNECTION', ''),
        'LAST_PING':  _p.get('LAST_PING', 0),
        'RX_FREQ':    _s(_p.get('RX_FREQ', '')),
        'TX_FREQ':    _s(_p.get('TX_FREQ', '')),
        'SLOTS':      _s(_p.get('SLOTS', '')),
        'PING_LOSS':  _p.get('PING_LOSS', 0),
    }


# Build a JSON-serializable view of the SYSTEMS config for consumers. Bytes
# fields are decoded and DMR IDs converted to integers; secrets (passphrases) and
# internal ACL structures are intentionally omitted.
def json_systems(_systems):
    s = _s
    out = {}
    for name, c in _systems.items():
        mode = c['MODE']
        view = {'MODE': mode, 'ENABLED': c['ENABLED']}
        if mode == 'SERVER':
            view['REPEAT'] = c.get('REPEAT', False)
            view['MAX_REPEATERS'] = c.get('MAX_REPEATERS')
            view['GROUP_HANGTIME'] = c.get('GROUP_HANGTIME', 0)
            repeaters = {}
            for pid, p in c['REPEATERS'].items():
                repeaters[str(int_id(pid))] = json_repeater(pid, p)
            view['REPEATERS'] = repeaters
        elif mode == 'OUTBOUND':
            stats = c.get('STATS', {})
            view.update({
                'RADIO_ID':    int_id(c['RADIO_ID']),
                'GROUP_HANGTIME': c.get('GROUP_HANGTIME', 0),
                'CALLSIGN':     s(c['CALLSIGN']),
                'LOCATION':     s(c['LOCATION']),
                'SERVER_IP':    c['SERVER_IP'],
                'SERVER_PORT':  c['SERVER_PORT'],
                'SLOTS':        s(c['SLOTS']),
                'STATS': {
                    'CONNECTION':          stats.get('CONNECTION', ''),
                    'CONNECTED':           stats.get('CONNECTED', 0),
                    'NUM_OUTSTANDING':     stats.get('NUM_OUTSTANDING', 0),
                },
            })
        elif mode == 'OPENBRIDGE':
            view.update({
                'NETWORK_ID':  int_id(c['NETWORK_ID']),
                'TARGET_IP':   c['TARGET_IP'],
                'TARGET_PORT': c['TARGET_PORT'],
            })
        out[name] = view
    return out


# Turn on TCP keepalive with aggressive timers so a silently-severed
# connection (NIC/interface flap, DHCP renew, firewall/conntrack eviction,
# router reboot -- anything that drops the flow without a clean FIN/RST) is
# detected by the OS within ~2 minutes instead of the default ~2 hours. The
# transport then errors, which unblocks the read loop and sheds the client.
# Only meaningful for non-loopback connections; harmless on loopback.
def _enable_tcp_keepalive(_writer, _idle=60, _intvl=15, _cnt=4):
    sock = _writer.get_extra_info('socket')
    if sock is None:
        return
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        if hasattr(socket, 'TCP_KEEPIDLE'):     # Linux
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, _idle)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, _intvl)
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, _cnt)
    except OSError as e:
        logger.warning('(REPORT) Could not set TCP keepalive: %s', e)


# Drop a client whose outbound buffer has grown past this, i.e. it is not
# reading -- a stuck/dead peer we haven't detected yet. Bounds memory so one
# wedged dashboard can't grow hblink3 without limit.
_REPORT_WRITE_BUFFER_LIMIT = 1 << 20   # 1 MiB


class ReportServer:
    def __init__(self, _config):
        self._config = _config
        self.clients = []   # list of asyncio.StreamWriter

    async def start(self):
        # Transport is TCP by default (dashboards commonly run on a separate host).
        # REPORT_TRANSPORT=unix binds a local Unix-domain socket instead -- a
        # same-box dashboard that can't NIC-flap or be conntrack-evicted, retiring
        # the whole silent-severance class. Mirrors hblink4's transport selector.
        reports = self._config['REPORTS']
        transport = reports.get('REPORT_TRANSPORT', 'tcp')
        allowed = reports['REPORT_CLIENTS']
        try:
            if transport == 'unix':
                path = reports.get('REPORT_SOCKET', '')
                # Remove a stale socket file left by an unclean exit before binding.
                if path and os.path.exists(path):
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
                server = await asyncio.start_unix_server(
                    lambda r, w: self._client_connected(r, w, allowed, unix=True), path=path)
                logger.info('(REPORT) HBlink reporting server listening on unix socket %s', path)
            else:
                server = await asyncio.start_server(
                    lambda r, w: self._client_connected(r, w, allowed, unix=False),
                    host='0.0.0.0', port=reports['REPORT_PORT'])
                logger.info('(REPORT) HBlink reporting server listening on port %s', reports['REPORT_PORT'])
        except OSError as e:
            logger.error('(REPORT) Reporting server could not bind (%s): %s', transport, e)
            return
        async with server:
            await server.serve_forever()

    async def _client_connected(self, reader, writer, allowed, unix=False):
        if unix:
            # Filesystem permissions govern a Unix socket -- no IP ACL, and a local
            # socket can't silently sever so TCP keepalive is moot.
            peer = 'unix'
        else:
            addr = writer.get_extra_info('peername')
            if '*' not in allowed and addr[0] not in allowed:
                logger.warning('(REPORT) Connection rejected from %s', addr[0])
                writer.close()
                return
            peer = '%s:%s' % (addr[0], addr[1])
            _enable_tcp_keepalive(writer)
        logger.info('(REPORT) Reporting client connected: %s', peer)
        self.clients.append(writer)
        self.send_config()
        self.send_bridge()
        try:
            while True:
                data = await reader.read(256)
                if not data:
                    break
        except asyncio.IncompleteReadError:
            pass
        except Exception as e:
            logger.warning('(REPORT) Reporting client error: %s', e)
        finally:
            if writer in self.clients:
                self.clients.remove(writer)
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass
            logger.info('(REPORT) Reporting client disconnected: %s', peer)

    def _send_json(self, obj):
        data = (json.dumps(obj) + '\n').encode()
        dead = []
        for writer in self.clients:
            # StreamWriter.write() buffers and almost never raises for a broken
            # peer, so a dead connection is caught two other ways: is_closing()
            # (set once the OS/keepalive has errored the transport) and an
            # over-limit write buffer (the client has stopped reading).
            if writer.is_closing():
                dead.append(writer)
                continue
            try:
                transport = writer.transport
                if transport is not None and \
                        transport.get_write_buffer_size() > _REPORT_WRITE_BUFFER_LIMIT:
                    logger.warning('(REPORT) Dropping unresponsive client %s (write buffer over limit)',
                                   writer.get_extra_info('peername'))
                    dead.append(writer)
                    continue
                writer.write(data)
            except Exception as e:
                logger.warning('(REPORT) Write error: %s', e)
                dead.append(writer)
        for w in dead:
            if w in self.clients:
                self.clients.remove(w)
            try:
                w.close()
            except Exception:
                pass

    def send_config(self):
        self._send_json({
            'type': 'config',
            'systems': json_systems(self._config['SYSTEMS']),
            'ping_time': self._config['GLOBAL'].get('PING_TIME', 5),
            'max_missed': self._config['GLOBAL'].get('MAX_MISSED', 3),
            # Dashboard flags a repeater's callsign gold at/above this ping-loss %.
            'ping_loss_warn': self._config['GLOBAL'].get('PING_LOSS_WARN', 5),
            # De-facto heartbeat interval; the dashboard sizes its "link dead"
            # read timeout relative to how often we actually push.
            'report_interval': self._config['REPORTS']['REPORT_INTERVAL'],
        })

    def send_bridge(self):
        pass  # Overridden by BridgeReportServer in bridge.py

    def send_bridge_event(self, _data):
        pass  # Overridden by BridgeReportServer in bridge.py

    # Granular repeater lifecycle delta (a repeater logging in or dropping), so the
    # dashboard reflects changes immediately instead of waiting for the next full
    # config push. _info is a json_repeater() view on 'connected', omitted on
    # 'disconnected'.
    def send_peer(self, _system, _radio_id, _action, _info=None):
        # Canonical vocabulary: 'repeater_connected' / 'repeater_disconnected' -- the
        # entity here is a REPEATER everywhere else in hblink3 (REPEATERS dict,
        # json_repeater, the UI) and in hblink4; the type carries the lifecycle,
        # _action is 'connected'|'disconnected'. (dmrlink3 emits peer_* -- IPSC peers.)
        evt = {'type': 'repeater_' + _action, 'system': _system, 'radio_id': _radio_id}
        if _info is not None:
            evt['info'] = _info
        self._send_json(evt)

    # True on the periodic ticks where a full state resync is due (a reconciliation
    # safety net, ~REPORT_RESYNC_SECONDS apart); on the other ticks send only a
    # tiny heartbeat so the dashboard's link-liveness timeout stays fed without
    # re-pushing full state. Real state changes travel as granular events
    # (send_peer, send_bridge), so the full push no longer needs to be frequent.
    def _resync_due(self):
        self._resync_tick = getattr(self, '_resync_tick', -1) + 1
        interval = max(1, self._config['REPORTS'].get('REPORT_INTERVAL', 10))
        every = max(1, round(REPORT_RESYNC_SECONDS / interval))
        if self._resync_tick % every == 0:
            return True
        self._send_json({'type': 'ping'})
        return False

    def periodic_push(self):
        if self._resync_due():
            self.send_config()


# ID ALIAS CREATION
# Download
def mk_aliases(_config):
    if not _config['ALIASES'].get('USE_ALIASES', True):
        logger.info('(GLOBAL) ID ALIAS MAPPER: disabled in configuration')
        return {}, {}, {}
    if _config['ALIASES']['TRY_DOWNLOAD'] == True:
        # Try updating peer aliases file
        result = try_download(_config['ALIASES']['PATH'], _config['ALIASES']['PEER_FILE'], _config['ALIASES']['PEER_URL'], _config['ALIASES']['STALE_TIME'])
        logger.info('(GLOBAL) %s', result)
        # Try updating subscriber aliases file
        result = try_download(_config['ALIASES']['PATH'], _config['ALIASES']['SUBSCRIBER_FILE'], _config['ALIASES']['SUBSCRIBER_URL'], _config['ALIASES']['STALE_TIME'])
        logger.info('(GLOBAL) %s', result)

    # Make Dictionaries
    peer_ids = mk_id_dict(_config['ALIASES']['PATH'], _config['ALIASES']['PEER_FILE'])
    if peer_ids:
        logger.info('(GLOBAL) ID ALIAS MAPPER: peer_ids dictionary is available')

    subscriber_ids = mk_id_dict(_config['ALIASES']['PATH'], _config['ALIASES']['SUBSCRIBER_FILE'])
    if subscriber_ids:
        logger.info('(GLOBAL) ID ALIAS MAPPER: subscriber_ids dictionary is available')

    talkgroup_ids = mk_id_dict(_config['ALIASES']['PATH'], _config['ALIASES']['TGID_FILE'])
    if talkgroup_ids:
        logger.info('(GLOBAL) ID ALIAS MAPPER: talkgroup_ids dictionary is available')

    return peer_ids, subscriber_ids, talkgroup_ids

#************************************************
#      MAIN PROGRAM LOOP STARTS HERE
#************************************************

if __name__ == '__main__':
    # Python modules we need
    import argparse
    import sys
    import os
    import signal

    # Change the current directory to the location of the application
    os.chdir(os.path.dirname(os.path.realpath(sys.argv[0])))

    # CLI argument parser - handles picking up the config file from the command line, and sending a "help" message
    parser = argparse.ArgumentParser()
    parser.add_argument('-c', '--config', action='store', dest='CONFIG_FILE', help='/full/path/to/config.file (usually hblink.cfg)')
    parser.add_argument('-l', '--logging', action='store', dest='LOG_LEVEL', help='Override config file logging level.')
    cli_args = parser.parse_args()

    # Ensure we have a path for the config file, if one wasn't specified, then use the execution directory
    if not cli_args.CONFIG_FILE:
        cli_args.CONFIG_FILE = os.path.dirname(os.path.abspath(__file__))+'/hblink.cfg'

    # Call the external routine to build the configuration dictionary
    CONFIG = config.build_config(cli_args.CONFIG_FILE)

    # Call the external routing to start the system logger
    if cli_args.LOG_LEVEL:
        CONFIG['LOGGER']['LOG_LEVEL'] = cli_args.LOG_LEVEL
    logger = log.config_logging(CONFIG['LOGGER'])
    logger.info('\n\nCopyright (c) 2013, 2014, 2015, 2016, 2018, 2019, 2020, 2021, 2026\n\tThe Regents of the K0USY Group. All rights reserved.\n')
    logger.debug('(GLOBAL) Logging system started, anything from here on gets logged')

    peer_ids, subscriber_ids, talkgroup_ids = mk_aliases(CONFIG)

    # The asyncio entry point: install signal handlers, start the reporting
    # server, bind a UDP endpoint for each enabled system, then wait for shutdown.
    async def async_main():
        loop = asyncio.get_running_loop()
        stop_event = asyncio.Event()

        def shutdown(signum):
            logger.info('(GLOBAL) SHUTDOWN: HBLINK IS TERMINATING WITH SIGNAL %s', signum)
            hblink_handler(signum, None)
            logger.info('(GLOBAL) SHUTDOWN: ALL SYSTEM HANDLERS EXECUTED - STOPPING')
            stop_event.set()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, shutdown, sig)

        # INITIALIZE THE REPORTING LOOP
        if CONFIG['REPORTS']['REPORT']:
            report_server = config_reports(CONFIG, ReportServer)
        else:
            report_server = None
            logger.info('(REPORT) TCP Socket reporting not configured')

        # HBlink instance creation
        logger.info('(GLOBAL) HBlink \'HBlink.py\' -- SYSTEM STARTING...')
        for system in CONFIG['SYSTEMS']:
            if CONFIG['SYSTEMS'][system]['ENABLED']:
                if CONFIG['SYSTEMS'][system]['MODE'] == 'OPENBRIDGE':
                    systems[system] = OPENBRIDGE(system, CONFIG, report_server)
                else:
                    systems[system] = HBSYSTEM(system, CONFIG, report_server)
                await loop.create_datagram_endpoint(
                    lambda s=systems[system]: s,
                    local_addr=(CONFIG['SYSTEMS'][system]['IP'], CONFIG['SYSTEMS'][system]['PORT']))
                logger.debug('(GLOBAL) %s instance created: %s, %s', CONFIG['SYSTEMS'][system]['MODE'], system, systems[system])

        await stop_event.wait()

    asyncio.run(async_main())
