#!/usr/bin/env python
#
# Regression tests for the asyncio migration's protocol mechanics -- the parts
# the routing harness does not exercise: the server login handshake state
# machine, the reporting server's netstring framing, and that the UDP send paths
# use transport.sendto(). Driven against mock transports (no real sockets).
#
# Run from the repo root:   venv/bin/python -m unittest discover -s tests

import asyncio
import json
import logging
import os
import sys
import unittest
from hashlib import sha256
from binascii import a2b_hex as bhex

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, _HERE)

import config
import hblink

# Quiet the protocol's INFO chatter (assertLogs elsewhere still works, since it
# temporarily lowers the level within its own context).
logging.getLogger('hblink').setLevel(logging.CRITICAL)
from dmr_utils3.utils import bytes_3, bytes_4
from const import RPTL, RPTK, RPTC, RPTACK, MSTNAK, DMRD, DMRC, DMRP, PEER_MAX, HBPF_SLT_VHEAD, HBPF_SLT_VTERM

CFG = config.build_config(os.path.join(_HERE, 'harness.cfg'))


class MockDatagramTransport:
    """Captures sendto(data, addr) like an asyncio DatagramTransport."""
    def __init__(self):
        self.sent = []

    def sendto(self, data, addr=None):
        self.sent.append((bytes(data), addr))


class MockStreamTransport:
    """Captures write(data) like an asyncio (TCP) Transport."""
    def __init__(self, peername=('127.0.0.1', 50001)):
        self.written = bytearray()
        self._peername = peername
        self.closed = False

    def write(self, data):
        self.written += data

    def get_extra_info(self, key):
        return self._peername if key == 'peername' else None

    def close(self):
        self.closed = True


class TestServerHandshake(unittest.TestCase):
    """Drive a SERVER through RPTL -> RPTK -> RPTC over datagram_received and
    assert the state machine and responses, exercising the asyncio rename
    (datagram_received) and transport.sendto path."""

    def setUp(self):
        self.server = hblink.HBSYSTEM('SERVER-1', CFG, None)
        self.server.transport = MockDatagramTransport()   # bypass connection_made's task
        self.peer_id = bytes_4(312000)
        self.addr = ('127.0.0.1', 50000)
        self.passphrase = CFG['SYSTEMS']['SERVER-1']['PASSPHRASE']

    def test_full_login_exchange(self):
        m = self.server
        # 1) Login request -> challenge
        m.datagram_received(RPTL + self.peer_id, self.addr)
        self.assertIn(self.peer_id, m._repeaters)
        self.assertEqual(m._repeaters[self.peer_id]['CONNECTION'], 'CHALLENGE_SENT')
        self.assertEqual(m.transport.sent[-1][0][:len(RPTACK)], RPTACK)

        # 2) Answer the challenge with the correct hash -> WAITING_CONFIG
        salt = bytes_4(m._repeaters[self.peer_id]['SALT'])
        calc = bhex(sha256(salt + self.passphrase).hexdigest())
        m.datagram_received(RPTK + self.peer_id + calc, self.addr)
        self.assertEqual(m._repeaters[self.peer_id]['CONNECTION'], 'WAITING_CONFIG')
        self.assertEqual(m.transport.sent[-1][0], RPTACK + self.peer_id)

        # 3) Send configuration -> connected
        rptc = RPTC + self.peer_id + b'TEST    ' + b'\x00' * 300
        m.datagram_received(rptc, self.addr)
        self.assertEqual(m._repeaters[self.peer_id]['CONNECTION'], 'YES')
        self.assertEqual(m.transport.sent[-1][0], RPTACK + self.peer_id)

    def test_wrong_passphrase_is_rejected(self):
        m = self.server
        m.datagram_received(RPTL + self.peer_id, self.addr)
        bad = bhex(sha256(b'\x00\x00\x00\x00' + b'wrong').hexdigest())
        m.datagram_received(RPTK + self.peer_id + bad, self.addr)
        # Peer removed and a NAK sent
        self.assertNotIn(self.peer_id, m._repeaters)
        self.assertEqual(m.transport.sent[-1][0][:6], MSTNAK)


class TestPeerEvents(unittest.TestCase):
    """The reconciliation sweep emits granular 'peer' connected/disconnected
    events so the dashboard reflects repeater changes without the full push."""

    def _server(self):
        captured = []

        class Rep:
            def send_peer(self, system, radio_id, action, info=None):
                captured.append((system, radio_id, action, info))

        srv = hblink.HBSYSTEM('SERVER-1', CFG, Rep())
        srv.transport = MockDatagramTransport()
        return srv, captured

    def _login(self, srv, radio_id=312000):
        pid = bytes_4(radio_id)
        addr = ('127.0.0.1', 50000)
        passphrase = CFG['SYSTEMS']['SERVER-1']['PASSPHRASE']
        srv.datagram_received(RPTL + pid, addr)
        salt = bytes_4(srv._repeaters[pid]['SALT'])
        calc = bhex(sha256(salt + passphrase).hexdigest())
        srv.datagram_received(RPTK + pid + calc, addr)
        srv.datagram_received(RPTC + pid + b'TEST    ' + b'\x00' * 300, addr)
        return pid

    def test_connected_event_on_login(self):
        srv, cap = self._server()
        self._login(srv)
        conn = [c for c in cap if c[2] == 'connected']
        self.assertEqual(len(conn), 1)
        self.assertEqual(conn[0][0], 'SERVER-1')      # system
        self.assertEqual(conn[0][1], 312000)          # radio_id
        self.assertIsNotNone(conn[0][3])              # info payload present
        self.assertEqual(conn[0][3]['RADIO_ID'], 312000)

    def test_no_duplicate_connected_event(self):
        srv, cap = self._server()
        self._login(srv)
        srv.report_peer_deltas()                      # a later sweep, nothing changed
        self.assertEqual(len([c for c in cap if c[2] == 'connected']), 1)

    def test_disconnected_event_on_timeout(self):
        srv, cap = self._server()
        pid = self._login(srv)
        srv._repeaters[pid]['LAST_PING'] = 0          # force the ping timeout
        srv.server_maintenance_loop()
        disc = [c for c in cap if c[2] == 'disconnected']
        self.assertEqual(len(disc), 1)
        self.assertEqual(disc[0][1], 312000)


def _dmrc_pdu(radio_id=302261, callsign=b'VE7RUC  '):
    """An MMDVMHost DMRC packet (CDMRGatewayNetwork::writeConfig): 119 bytes."""
    return (DMRC + bytes_4(radio_id) + callsign + b'445075000' + b'440075000' + b'01' + b'01' + b'3'
            + b'20240210_PS4'.ljust(40) + b'MMDVM_MMDVM_HS_Dual_Hat'.ljust(40))


def _dmrc_server(max_repeaters=1, login='DMRC', reg_acl=None):
    import copy
    cfg = copy.deepcopy(CFG)
    cfg['SYSTEMS']['SERVER-1']['MAX_REPEATERS'] = max_repeaters
    cfg['SYSTEMS']['SERVER-1']['LOGIN'] = login
    cfg['SYSTEMS']['SERVER-1']['REPEATERS'] = {}   # other tests leave theirs in CFG
    if reg_acl is not None:
        cfg['SYSTEMS']['SERVER-1']['REG_ACL'] = config.acl_build(reg_acl, PEER_MAX)
    captured = []

    class Rep:
        def send_peer(self, system, radio_id, action, info=None):
            captured.append((system, radio_id, action))

    srv = hblink.HBSYSTEM('SERVER-1', cfg, Rep())
    srv.transport = MockDatagramTransport()
    return srv, captured


class TestDmrcLogin(unittest.TestCase):
    """LOGIN: DMRC: MMDVMHost's DMRGateway link (Type=Gateway) as a repeater login.
    The DMRC re-send every 10 s is the keepalive. Keepalive handling from ve7cnc's
    PR #6: VE7RUC (2026-12-15) flapped every ~20 s on a MAX_REPEATERS: 1 system
    because each re-send was counted as a new repeater."""

    PID = bytes_4(302261)
    ADDR = ('203.0.113.5', 33536)

    def test_pdu_is_mmdvmhost_length(self):
        self.assertEqual(len(_dmrc_pdu()), hblink.DMRC_LEN)

    def test_login(self):
        srv, cap = _dmrc_server()
        srv.datagram_received(_dmrc_pdu(), self.ADDR)
        r = srv._repeaters[self.PID]
        self.assertEqual(r['CALLSIGN'], b'VE7RUC  ')
        self.assertEqual(r['COLORCODE'], b'01')
        self.assertEqual(r['SLOTS'], b'3')
        self.assertEqual(r['PACKAGE_ID'].rstrip(), b'MMDVM_MMDVM_HS_Dual_Hat')
        self.assertEqual([c[2] for c in cap], ['connected'])   # reported at once
        self.assertEqual(srv.transport.sent, [])               # nothing is sent back

    def test_resend_is_a_keepalive_not_a_second_repeater(self):
        srv, cap = _dmrc_server()
        srv.datagram_received(_dmrc_pdu(), self.ADDR)
        connected = srv._repeaters[self.PID]['CONNECTED']
        srv._repeaters[self.PID]['LAST_PING'] = 0               # as if long ago
        srv.datagram_received(_dmrc_pdu(), self.ADDR)
        r = srv._repeaters[self.PID]
        self.assertGreater(r['LAST_PING'], 0)                   # liveness refreshed
        self.assertEqual(r['PINGS_RECEIVED'], 1)
        self.assertEqual(r['CONNECTED'], connected)             # uptime keeps counting
        srv.server_maintenance_loop()
        self.assertIn(self.PID, srv._repeaters)                 # not timed out
        self.assertEqual([c[2] for c in cap], ['connected'])

    def test_resend_from_a_new_port_follows_it(self):
        srv, _ = _dmrc_server()
        srv.datagram_received(_dmrc_pdu(), self.ADDR)
        srv.datagram_received(_dmrc_pdu(), (self.ADDR[0], 40000))
        self.assertEqual(srv._repeaters[self.PID]['SOCKADDR'], (self.ADDR[0], 40000))
        self.assertEqual(srv._repeaters[self.PID]['PORT'], 40000)

    def test_resend_from_a_new_ip_does_not_take_it_over(self):
        # A DMRC has no password: a new address must not redirect a repeater's
        # traffic, nor keep a dead registration alive.
        srv, _ = _dmrc_server()
        srv.datagram_received(_dmrc_pdu(), self.ADDR)
        srv._repeaters[self.PID]['LAST_PING'] = 0
        srv.datagram_received(_dmrc_pdu(), ('198.51.100.66', 6666))
        r = srv._repeaters[self.PID]
        self.assertEqual(r['SOCKADDR'], self.ADDR)
        self.assertEqual(r['LAST_PING'], 0)
        srv.server_maintenance_loop()
        self.assertNotIn(self.PID, srv._repeaters)
        srv.datagram_received(_dmrc_pdu(), ('198.51.100.66', 6666))   # moved: logs in again
        self.assertEqual(srv._repeaters[self.PID]['SOCKADDR'], ('198.51.100.66', 6666))

    def test_a_second_repeater_is_still_refused(self):
        srv, _ = _dmrc_server()
        srv.datagram_received(_dmrc_pdu(), self.ADDR)
        srv.datagram_received(_dmrc_pdu(302262), ('203.0.113.9', 33536))
        self.assertNotIn(bytes_4(302262), srv._repeaters)

    def test_reg_acl_is_applied(self):
        srv, _ = _dmrc_server(reg_acl='PERMIT:302262')
        srv.datagram_received(_dmrc_pdu(), self.ADDR)
        self.assertEqual(srv._repeaters, {})

    def test_short_pdu_is_refused(self):
        srv, _ = _dmrc_server()
        srv.datagram_received(_dmrc_pdu()[:91], self.ADDR)     # the 2020-08 format
        self.assertEqual(srv._repeaters, {})

    def test_dmrd_is_taken_from_a_registered_repeater(self):
        srv, _ = _dmrc_server()
        got = []
        srv.dmrd_received = lambda *a: got.append(a)
        dmrd = DMRD + b'\x00' + bytes_3(3120001) + bytes_3(9) + self.PID + bytes([HBPF_SLT_VHEAD | 0x20]) + bytes_4(1) + b'\x00' * 35
        srv.datagram_received(dmrd, self.ADDR)
        self.assertEqual(got, [])                                # not registered yet
        srv.datagram_received(_dmrc_pdu(), self.ADDR)
        srv.datagram_received(dmrd, self.ADDR)
        self.assertEqual(len(got), 1)
        srv.datagram_received(dmrd, ('198.51.100.66', 33536))    # same ID, other address
        self.assertEqual(len(got), 1)

    def test_hbp_login_is_refused(self):
        # No mixing: a password login never shares a system with DMRC logins.
        srv, _ = _dmrc_server(max_repeaters=10)
        srv.datagram_received(RPTL + bytes_4(312000), ('127.0.0.1', 50000))
        self.assertEqual(srv._repeaters, {})
        self.assertEqual(srv.transport.sent[-1][0], MSTNAK + bytes_4(312000))

    def test_dmrp_cannot_log_in(self):
        # MMDVMHost from 2026-07 on: a 4-byte DMRP with no repeater ID.
        srv, _ = _dmrc_server()
        srv.datagram_received(DMRP, self.ADDR)
        self.assertEqual(srv._repeaters, {})

    def test_refusals_are_logged_once_per_address(self):
        srv, _ = _dmrc_server()
        srv.datagram_received(_dmrc_pdu(), self.ADDR)
        with self.assertLogs('hblink', 'WARNING') as logs:
            for _ in range(5):
                srv.datagram_received(_dmrc_pdu(302262), ('203.0.113.9', 33536))
            srv.datagram_received(_dmrc_pdu(302263), ('203.0.113.10', 33536))
        self.assertEqual(len(logs.records), 2)


class TestHbpSystemRefusesDmrc(unittest.TestCase):
    """LOGIN: HBP (the default) never takes a DMRC login."""

    def test_default_is_hbp(self):
        srv = hblink.HBSYSTEM('SERVER-1', CFG, None)
        self.assertEqual(CFG['SYSTEMS']['SERVER-1']['LOGIN'], 'HBP')
        # The handler is chosen once, at start-up: an HBP system runs the HBP handler
        # with no per-packet login-type test.
        self.assertEqual(srv.datagram_received, srv.server_datagram_received)

    def test_dmrc_is_not_a_login(self):
        srv, cap = _dmrc_server(login='HBP')
        srv.datagram_received(_dmrc_pdu(), ('203.0.113.5', 33536))
        self.assertEqual(srv._repeaters, {})
        self.assertEqual(cap, [])

    def test_dmrc_cannot_touch_an_hbp_repeater(self):
        # The hijack PR #6's port-follow allowed: a forged DMRC carrying the ID of a
        # repeater that logged in with the passphrase.
        srv = hblink.HBSYSTEM('SERVER-1', CFG, None)
        srv.transport = MockDatagramTransport()
        pid, addr = bytes_4(312000), ('198.51.100.1', 50000)
        srv.datagram_received(RPTL + pid, addr)
        salt = bytes_4(srv._repeaters[pid]['SALT'])
        srv.datagram_received(RPTK + pid + bhex(sha256(salt + CFG['SYSTEMS']['SERVER-1']['PASSPHRASE']).hexdigest()), addr)
        srv.datagram_received(RPTC + pid + b'GOOD    ' + b'\x00' * 300, addr)
        srv._repeaters[pid]['LAST_PING'] = 0
        srv.datagram_received(_dmrc_pdu(312000), ('203.0.113.66', 6666))
        self.assertEqual(srv._repeaters[pid]['SOCKADDR'], addr)
        self.assertEqual(srv._repeaters[pid]['LAST_PING'], 0)


class TestLoginConfig(unittest.TestCase):
    """The LOGIN setting in config.py."""

    def _parse(self, mode='SERVER', login=None):
        import configparser
        p = configparser.ConfigParser()
        p.add_section('S')
        p.set('S', 'MODE', mode)
        if login is not None:
            p.set('S', 'LOGIN', login)
        return config._parse_login(p, 'S')

    def test_absent_is_hbp(self):
        self.assertEqual(self._parse(), 'HBP')

    def test_values(self):
        self.assertEqual(self._parse(login='dmrc'), 'DMRC')
        self.assertEqual(self._parse(login=' HBP '), 'HBP')

    def test_unknown_value_is_fatal(self):
        with self.assertRaises(SystemExit):
            self._parse(login='GATEWAY')

    def test_login_off_a_server_is_fatal(self):
        for mode in ('OUTBOUND', 'OPENBRIDGE'):
            with self.subTest(mode=mode), self.assertRaises(SystemExit):
                self._parse(mode=mode, login='HBP')

    def test_passphrase_optional_only_for_dmrc(self):
        import configparser, tempfile
        p = configparser.ConfigParser()
        p.read(os.path.join(_HERE, 'harness.cfg'))
        p.remove_option('SERVER-1', 'PASSPHRASE')
        for login, ok in (('DMRC', True), ('HBP', False)):
            p.set('SERVER-1', 'LOGIN', login)
            with self.subTest(login=login), tempfile.NamedTemporaryFile('w', suffix='.cfg') as f:
                p.write(f)
                f.flush()
                if ok:
                    self.assertEqual(config.build_config(f.name)['SYSTEMS']['SERVER-1']['LOGIN'], 'DMRC')
                else:
                    with self.assertRaises(SystemExit):
                        config.build_config(f.name)

    def test_reg_acl_names_peers(self):
        for acl, names in (('PERMIT:ALL', False), ('', False), ('DENY:1', False),
                           ('PERMIT:302261', True), ('PERMIT:3022-3029', True)):
            with self.subTest(acl=acl):
                self.assertEqual(config.reg_acl_names_peers(config.acl_build(acl, PEER_MAX)), names)

    def test_open_reg_acl_warns_loudly(self):
        with self.assertLogs('hblink', 'WARNING') as logs:
            _dmrc_server()
        self.assertTrue(any('ANYONE ON THE INTERNET' in r.getMessage() for r in logs.records))
        with self.assertLogs('hblink', 'WARNING') as logs:
            _dmrc_server(reg_acl='PERMIT:302261')
        self.assertFalse(any('ANYONE ON THE INTERNET' in r.getMessage() for r in logs.records))


class TestPingQuality(unittest.TestCase):
    """Per-repeater ping-loss %: self-calibrated cadence, decaying, cadence-agnostic."""

    def _server(self):
        srv = hblink.HBSYSTEM('SERVER-1', CFG, None)
        srv.transport = MockDatagramTransport()
        return srv

    def _feed_pings(self, srv, pid, times):
        # Drive _note_ping with an explicit sequence of arrival timestamps.
        prev = times[0]
        srv._note_ping(pid, times[0], 0)              # first ping, seeds
        for t in times[1:]:
            srv._note_ping(pid, t, prev)
            prev = t

    def test_clean_pings_zero_loss(self):
        srv = self._server()
        pid = bytes_4(312000)
        self._feed_pings(srv, pid, [i * 10.0 for i in range(30)])   # every 10s, no gaps
        self.assertEqual(srv._ping_loss_pct(pid, 300.0), 0)

    def test_slower_cadence_is_not_loss(self):
        srv = self._server()
        pid = bytes_4(312000)
        # Pings every 30s (much slower than GLOBAL PING_TIME) must NOT read as loss.
        self._feed_pings(srv, pid, [i * 30.0 for i in range(20)])
        self.assertEqual(srv._ping_loss_pct(pid, 600.0), 0)

    def test_dropped_pings_register_loss(self):
        srv = self._server()
        pid = bytes_4(312000)
        # Establish a 10s cadence, then drop roughly 1 of every 3 pings.
        times = [i * 10.0 for i in range(10)]         # clean baseline
        t = times[-1]
        for k in range(20):
            t += 30.0 if k % 3 == 0 else 10.0         # every 3rd interval misses 2 pings
            times.append(t)
        self._feed_pings(srv, pid, times)
        loss = srv._ping_loss_pct(pid, times[-1])
        self.assertGreater(loss, 10)                  # clearly lossy
        self.assertLess(loss, 60)

    def test_loss_registers_then_ages_out(self):
        win = CFG['GLOBAL']['PING_LOSS_WINDOW'] * 60   # seconds
        pid = bytes_4(312000)
        # Clean warmup (calibrates base=10s), then a burst of dropped pings.
        times = [i * 10.0 for i in range(6)]
        t = times[-1]
        for _ in range(5):                            # 5 drops: 20s gaps = lost pings
            t += 20.0
            times.append(t)
        srv = self._server()
        self._feed_pings(srv, pid, times)
        self.assertGreater(srv._ping_loss_pct(pid, times[-1]), 0)   # loss registered

        # Same start, then clean pings filling more than the whole window: the old
        # loss must fall out of the window and the figure return to 0.
        loss_end = times[-1]              # fix the bound BEFORE extending `times`
        while t < loss_end + win + 30:    # (appending inside made times[-1] track t -> infinite loop)
            t += 10.0
            times.append(t)
        srv2 = self._server()
        self._feed_pings(srv2, pid, times)
        self.assertEqual(srv2._ping_loss_pct(pid, times[-1]), 0)


class MockWriteTransport:
    """Mimics enough of an asyncio Transport for ReportServer._send_json."""
    def __init__(self, buffer_size=0):
        self._buffer_size = buffer_size

    def get_write_buffer_size(self):
        return self._buffer_size


class MockAsyncWriter:
    """Mimics enough of an asyncio StreamWriter for ReportServer."""
    def __init__(self, peername=('127.0.0.1', 51000), closing=False, buffer_size=0):
        self.written = bytearray()
        self._peername = peername
        self._closing = closing
        self.closed = False
        self.transport = MockWriteTransport(buffer_size)

    def write(self, data):
        self.written += data

    def is_closing(self):
        return self._closing

    def close(self):
        self.closed = True
        self._closing = True

    def get_extra_info(self, key):
        # 'socket' returns None so keepalive tuning is skipped in tests.
        return {'peername': self._peername, 'socket': None}.get(key)


class MockAsyncReader:
    """Async reader that yields the given chunks then EOF (b'')."""
    def __init__(self, chunks=()):
        self._chunks = list(chunks)

    async def read(self, _n):
        return self._chunks.pop(0) if self._chunks else b''


class TestReportingNDJSON(unittest.TestCase):
    # Exercises the asyncio ReportServer: the client ACL, and the write path's
    # shedding of dead/unresponsive clients (is_closing() or an over-limit write
    # buffer). Uses mock reader/writer objects -- no real sockets or config.
    def _server(self):
        return hblink.ReportServer({})

    def test_send_json_emits_one_terminated_line(self):
        srv = self._server()
        w = MockAsyncWriter()
        srv.clients.append(w)
        srv._send_json({'type': 'ping', 'n': 1})
        data = bytes(w.written)
        self.assertTrue(data.endswith(b'\n'))
        self.assertEqual(json.loads(data), {'type': 'ping', 'n': 1})
        self.assertEqual(data.count(b'\n'), 1)

    def test_send_json_sheds_closing_writer(self):
        srv = self._server()
        alive, dead = MockAsyncWriter(), MockAsyncWriter(closing=True)
        srv.clients.extend([alive, dead])
        srv._send_json({'type': 'ping'})
        self.assertIn(alive, srv.clients)
        self.assertNotIn(dead, srv.clients)      # is_closing() -> shed
        self.assertEqual(bytes(dead.written), b'')

    def test_send_json_sheds_unresponsive_writer(self):
        srv = self._server()
        stuck = MockAsyncWriter(buffer_size=(2 << 20))   # over the 1 MiB limit
        srv.clients.append(stuck)
        srv._send_json({'type': 'ping'})
        self.assertNotIn(stuck, srv.clients)     # not reading -> shed and closed
        self.assertTrue(stuck.closed)

    def test_disallowed_client_is_closed(self):
        srv = self._server()
        w = MockAsyncWriter(peername=('10.9.9.9', 1234))   # not in allowed list
        asyncio.run(srv._client_connected(MockAsyncReader(), w, allowed=['127.0.0.1']))
        self.assertTrue(w.closed)
        self.assertNotIn(w, srv.clients)

    def test_json_systems_omits_secrets(self):
        view = hblink.json_systems(CFG['SYSTEMS'])
        for sysview in view.values():
            self.assertNotIn('PASSPHRASE', sysview)
            self.assertNotIn('SUB_ACL', sysview)

    def test_nul_padded_config_fields_are_stripped(self):
        # str.strip() leaves NUL in place; unstripped it reaches consumers as
        # "W0UK\u0000..." in the JSON and makes float() on a latitude raise.
        peer = {
            'CALLSIGN': b'W0UK\x00\x00\x00\x00',
            'LOCATION': b'Lawrence, KS\x00\x00\x00\x00\x00\x00\x00\x00',
            'RX_FREQ':  b'144850000',
            'SLOTS':    b'3',
        }
        view = hblink.json_repeater(bytes_4(3120666), peer)
        self.assertEqual(view['CALLSIGN'], 'W0UK')
        self.assertEqual(view['LOCATION'], 'Lawrence, KS')
        self.assertNotIn('\x00', json.dumps(view))

    def test_outbound_config_blob_matches_dmrgateway_format(self):
        # Send side: the OUTBOUND blob against DMRGateway's format string
        # verbatim. REPEATER-1 is the harness's OUTBOUND system.
        c = CFG['SYSTEMS']['REPEATER-1']
        blob = b''.join([
            c['CALLSIGN'], c['RX_FREQ'], c['TX_FREQ'], c['TX_POWER'],
            c['COLORCODE'], c['LATITUDE'], c['LONGITUDE'], c['HEIGHT'],
            c['LOCATION'], c['DESCRIPTION'], c['SLOTS'], c['URL'],
            c['SOFTWARE_ID'], c['PACKAGE_ID'],
        ])
        expected = (
            "%-8.8s%09u%09u%02u%02u%8.8s%9.9s%03d%-20.20s%-19.19s%c"
            "%-124.124s%-40.40s%-40.40s" % (
                'W1ABC', 449000000, 444000000, 25, 1, '38.0000', '-095.0000',
                75, 'Anywhere, USA', 'harness peer', '1', 'www.w1abc.org',
                '20170620', 'MMDVM_HBlink',
            )
        ).encode()
        self.assertEqual(blob, expected)
        self.assertEqual(len(blob), 294)
        self.assertNotIn(0, blob)
        self.assertEqual(c['TX_POWER'], b'25')
        self.assertEqual(c['COLORCODE'], b'01')     # "%02u" -- not b'1 '
        self.assertEqual(c['HEIGHT'], b'075')       # "%03d"

    def test_space_padded_config_fields_still_strip(self):
        peer = {'CALLSIGN': b'WA0EDA  ', 'LOCATION': b'Lawrence, KS        '}
        view = hblink.json_repeater(bytes_4(312000), peer)
        self.assertEqual(view['CALLSIGN'], 'WA0EDA')
        self.assertEqual(view['LOCATION'], 'Lawrence, KS')


class TestBridgeStreamEvents(unittest.TestCase):
    # BridgeReportServer.send_bridge_event() turns the CSV strings the routing
    # code emits into JSON stream events. Capture _send_json to inspect them.
    def _server(self):
        import bridge
        srv = bridge.BridgeReportServer({})
        captured = []
        srv._send_json = captured.append
        return srv, captured

    def test_start_csv_becomes_json(self):
        srv, cap = self._server()
        srv.send_bridge_event(b'GROUP VOICE,START,RX,SERVER-1,123,312000,3120001,1,3100')
        self.assertEqual(cap[0], {
            'type': 'stream_start', 'call_type': 'GROUP VOICE', 'action': 'START',
            'trx': 'RX', 'system': 'SERVER-1', 'stream_id': 123, 'peer': 312000,
            'src': 3120001, 'slot': 1, 'dst': 3100})

    def test_end_csv_includes_duration(self):
        srv, cap = self._server()
        srv.send_bridge_event('GROUP VOICE,END,TX,SERVER-1,123,312000,3120001,2,3100,4.20')
        self.assertEqual(cap[0]['type'], 'stream_end')
        self.assertEqual(cap[0]['action'], 'END')
        self.assertEqual(cap[0]['slot'], 2)
        self.assertEqual(cap[0]['duration'], 4.20)


class TestOpenBridgeSlotAdmission(unittest.TestCase):
    """OpenBridge carries all traffic on TS1 by protocol -- group and unit alike.
    A frame arriving on TS2 is rejected at ingress; nothing admits it.

    Driven through datagram_received -- the routing harness calls dmrd_received
    directly and so bypasses this admission check.
    """

    PASSPHRASE = CFG['SYSTEMS']['OBP-1']['PASSPHRASE']

    def _frame(self, *, slot, unit, stream_id=b'\x00\x00\x00\x01'):
        # 53-byte DMRD: hdr(4) seq(1) rf_src(3) dst(3) peer(4) bits(1) sid(4) dmrpkt(33).
        # bits: bit7 slot2, bit6 unit, bits5-4 frame type (2 = data sync), bits3-0 vseq.
        bits = (0x80 if slot == 2 else 0) | (0x40 if unit else 0) | 0x20 | HBPF_SLT_VHEAD
        data = b''.join([DMRD, b'\x00', bytes_3(312000), bytes_3(3100), bytes_4(3129100),
                         bytes([bits]), stream_id, bytes(33)])
        self.assertEqual(len(data), 53)
        from hashlib import sha1
        from hmac import new as hmac_new
        return data + hmac_new(self.PASSPHRASE, data, sha1).digest()

    def _obp(self):
        """An OPENBRIDGE whose dmrd_received only records that it was reached."""
        obp = hblink.OPENBRIDGE('OBP-1', CFG, None)
        seen = []
        obp.dmrd_received = lambda *a, **kw: seen.append(a)
        return obp, seen, CFG['SYSTEMS']['OBP-1']['TARGET_SOCK']

    def test_ts2_rejected(self):
        # The regression these tests exist for: a BOTH_SLOTS setting used to admit
        # TS2 here -- group traffic that routing then discarded silently (OBP rows
        # are TS1), and unit traffic whose slot no peer would honor.
        for call in ('group', 'unit'):
            with self.subTest(call_type=call):
                obp, seen, sock = self._obp()
                obp.datagram_received(self._frame(slot=2, unit=(call == 'unit')), sock)
                self.assertEqual(seen, [])

    def test_ts1_accepted(self):
        for call in ('group', 'unit'):
            with self.subTest(call_type=call):
                obp, seen, sock = self._obp()
                obp.datagram_received(self._frame(slot=1, unit=(call == 'unit')), sock)
                self.assertEqual(len(seen), 1)
                self.assertEqual(seen[0][4], 1)       # _slot
                self.assertEqual(seen[0][5], call)    # _call_type


class TestOpenBridgeDiscardLogging(unittest.TestCase):
    """A discarded OBP frame names its cause: wrong source socket or bad HMAC."""

    PASSPHRASE = TestOpenBridgeSlotAdmission.PASSPHRASE
    _frame = TestOpenBridgeSlotAdmission._frame
    _obp = TestOpenBridgeSlotAdmission._obp

    def _discard(self, packet, sockaddr):
        obp, seen, _ = self._obp()
        with self.assertLogs('hblink', level='INFO') as cm:
            obp.datagram_received(packet, sockaddr)
        self.assertEqual(seen, [])
        self.assertEqual(len(cm.output), 1)
        return cm.output[0]

    def test_wrong_source_port(self):
        ip, port = CFG['SYSTEMS']['OBP-1']['TARGET_SOCK']
        msg = self._discard(self._frame(slot=1, unit=False), (ip, port + 1))
        self.assertIn('unexpected source %s:%s' % (ip, port + 1), msg)
        self.assertIn('expected TARGET_IP:TARGET_PORT %s:%s' % (ip, port), msg)
        self.assertNotIn('HMAC', msg)

    def test_bad_hmac(self):
        sock = CFG['SYSTEMS']['OBP-1']['TARGET_SOCK']
        frame = self._frame(slot=1, unit=False)
        msg = self._discard(frame[:53] + bytes(20), sock)
        self.assertIn('HMAC failed', msg)
        self.assertNotIn('unexpected source', msg)

    def test_wrong_source_and_bad_hmac_reports_source(self):
        ip, port = CFG['SYSTEMS']['OBP-1']['TARGET_SOCK']
        frame = self._frame(slot=1, unit=False)
        msg = self._discard(frame[:53] + bytes(20), (ip, port + 1))
        self.assertIn('unexpected source', msg)


class TestOpenBridgePassphrase(unittest.TestCase):
    """OBP PASSPHRASE is used whole as the HMAC key, up to 80 characters."""

    def _parse(self, _value):
        import configparser
        parser = configparser.ConfigParser()
        parser.add_section('OBP-1')
        parser.set('OBP-1', 'PASSPHRASE', _value)
        return config._parse_obp_passphrase(parser, 'OBP-1')

    def test_short_key_unpadded(self):
        self.assertEqual(self._parse('password'), b'password')

    def test_short_key_hmac_unchanged(self):
        # The former NUL padding to 20 bytes is HMAC-neutral (HMAC zero-pads the
        # key to the block size), so existing short-key links still verify.
        from hashlib import sha1
        from hmac import new as hmac_new
        data = bytes(53)
        self.assertEqual(hmac_new(self._parse('password'), data, sha1).digest(),
                         hmac_new(b'password'.ljust(20, b'\x00'), data, sha1).digest())

    def test_long_key_not_truncated(self):
        key = 'k' * 21
        self.assertEqual(self._parse(key), key.encode())
        self.assertEqual(self._parse('k' * 80), b'k' * 80)

    def test_over_80_rejected(self):
        with self.assertRaises(SystemExit):
            self._parse('k' * 81)


class TestTransportSend(unittest.TestCase):
    def test_openbridge_send_uses_sendto_to_target(self):
        obp = hblink.OPENBRIDGE('OBP-1', CFG, None)
        obp.transport = MockDatagramTransport()
        # 20-byte DMRD header + payload; send_system rewrites peer id and appends HMAC
        pkt = DMRD + b'\x00' + b'\x11\x22\x33' + b'\x00\x00\x09' + b'\xaa\xbb\xcc\xdd' + b'\x00' + b'\x00\x00\x00\x01' + b'\x00' * 33
        obp.send_system(pkt)
        self.assertEqual(len(obp.transport.sent), 1)
        data, addr = obp.transport.sent[0]
        self.assertEqual(addr, (CFG['SYSTEMS']['OBP-1']['TARGET_IP'], CFG['SYSTEMS']['OBP-1']['TARGET_PORT']))
        # NETWORK_ID was written into the peer-id slot [11:15]
        self.assertEqual(data[11:15], CFG['SYSTEMS']['OBP-1']['NETWORK_ID'])

    def test_outbound_site_beacon_is_log_only(self):
        peer = hblink.HBSYSTEM('REPEATER-1', CFG, None)
        peer.transport = MockDatagramTransport()
        before = peer._stats.copy()
        packet = b'RPTSBKN' + peer._config['RADIO_ID']
        with self.assertLogs('hblink', 'DEBUG') as logs:
            peer.outbound_datagram_received(packet, peer._config['SERVER_SOCKADDR'])
        self.assertEqual([r.levelno for r in logs.records], [logging.DEBUG])
        self.assertIn('RPTSBKN', logs.output[0])
        self.assertEqual(peer._stats, before)
        self.assertEqual(peer.transport.sent, [])

    def test_outbound_rejects_invalid_beacons_and_unknown_commands(self):
        peer = hblink.HBSYSTEM('REPEATER-1', CFG, None)
        addr = peer._config['SERVER_SOCKADDR']
        packet = b'RPTSBKN' + peer._config['RADIO_ID']
        wrong_id = packet[:-1] + bytes([packet[-1] ^ 1])
        for data in (packet[:-1], packet + b'x', wrong_id):
            with self.subTest(data=data), self.assertLogs('hblink', 'WARNING') as logs:
                peer.outbound_datagram_received(data, addr)
            self.assertIn('Ignoring RPTSBKN', logs.output[0])
        with self.assertLogs('hblink', 'ERROR') as logs:
            peer.outbound_datagram_received(b'RPTSXYZ' + packet[7:], addr)
        self.assertIn('invalid command', logs.output[0])

    def test_outbound_send_server_uses_sendto(self):
        peer = hblink.HBSYSTEM('REPEATER-1', CFG, None)
        peer.transport = MockDatagramTransport()
        pkt = DMRD + b'\x00' + b'\x11\x22\x33' + b'\x00\x00\x09' + b'\xaa\xbb\xcc\xdd' + b'\x00' + b'\x00\x00\x00\x01' + b'\x00' * 33
        # A logged-in outbound system sends call traffic to its server via sendto.
        peer._stats['CONNECTION'] = 'YES'
        peer.send_server(pkt)
        self.assertEqual(len(peer.transport.sent), 1)
        _, addr = peer.transport.sent[0]
        self.assertEqual(addr, CFG['SYSTEMS']['REPEATER-1']['SERVER_SOCKADDR'])

    def test_outbound_send_server_drops_dmrd_when_not_connected(self):
        peer = hblink.HBSYSTEM('REPEATER-1', CFG, None)
        peer.transport = MockDatagramTransport()
        peer._stats['CONNECTION'] = 'NO'
        pkt = DMRD + b'\x00' + b'\x11\x22\x33' + b'\x00\x00\x09' + b'\xaa\xbb\xcc\xdd' + b'\x00' + b'\x00\x00\x00\x01' + b'\x00' * 33
        peer.send_server(pkt)
        self.assertEqual(peer.transport.sent, [])          # call traffic dropped
        # but login/keepalive packets still go out
        peer.send_server(RPTL + b'\x00\x00\x00\x01')
        self.assertEqual(len(peer.transport.sent), 1)


class TestSupersessionEnd(unittest.TestCase):
    """routerHBP._end_slot_stream emits a matching END for a slot's un-terminated
    stream (superseded by a new stream, or timed out) so consumers don't leak it."""

    def _router(self):
        import bridge
        cfg = {'REPORTS': {'REPORT': True}, 'SYSTEMS': CFG['SYSTEMS']}
        bridge.CONFIG = cfg
        captured = []

        class Rep:
            def send_bridge_event(self, data, extra=None):
                captured.append(data.decode() if isinstance(data, (bytes, bytearray)) else data)

        return bridge.routerHBP('SERVER-1', cfg, Rep()), captured

    def _activate(self, st, ct='GROUP VOICE'):
        st['RX_TYPE'] = HBPF_SLT_VHEAD          # an active (non-terminated) stream
        st['RX_TERMINATED'] = False
        st['RX_CT'] = ct
        st['RX_STREAM_ID'] = bytes_4(12345)
        st['RX_PEER'] = bytes_4(312100)
        st['RX_RFS'] = bytes_3(3120001)
        st['RX_TGID'] = bytes_3(3100)
        st['RX_START'] = 100.0
        st['RX_TIME'] = 104.2

    def test_emits_end_and_marks_terminated(self):
        r, cap = self._router()
        self._activate(r.STATUS[1])
        r._end_slot_stream(1)
        self.assertEqual(cap, ['GROUP VOICE,END,RX,SERVER-1,12345,312100,3120001,1,3100,4.20'])
        self.assertTrue(r.STATUS[1]['RX_TERMINATED'])
        # idempotent: a second call (already terminated) emits nothing more
        r._end_slot_stream(1)
        self.assertEqual(len(cap), 1)

    def test_unit_call_type_preserved(self):
        r, cap = self._router()
        self._activate(r.STATUS[2], ct='UNIT VOICE')
        r._end_slot_stream(2)
        self.assertTrue(cap[0].startswith('UNIT VOICE,END,RX,SERVER-1,12345,'))

    def test_no_event_for_idle_slot(self):
        r, cap = self._router()
        r._end_slot_stream(1)                   # slot starts terminated (RX_TERMINATED == True)
        self.assertEqual(cap, [])


if __name__ == '__main__':
    unittest.main()
