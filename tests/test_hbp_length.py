#!/usr/bin/env python
#
# Regression test: DMRD length across the OpenBridge boundary. OpenBridge DMRD has
# no BER/RSSI trailer (53 bytes + HMAC); HBP DMRD is 55 bytes, and current
# DMRGateway drops a 53-byte DMRD. OPENBRIDGE.datagram_received adds the trailer as
# 0x00/0x00 on the way in and send_system strips it on the way out. Unit calls from
# OBP used to reach HBP systems at 53 bytes.
#
# Run from the repo root:   venv/bin/python -m unittest discover -s tests

import os
import sys
import unittest
from hashlib import sha1
from hmac import new as hmac_new

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, _HERE)

from dmr_utils3.utils import bytes_3, bytes_4
import hblink
import harness


def _member(system, ts, tgid):
    return {'SYSTEM': system, 'TS': ts, 'TGID': tgid, 'ACTIVE': True,
            'TIMEOUT': 2, 'TO_TYPE': 'NONE', 'ON': [], 'OFF': [], 'RESET': []}


_SRC, _DST_UNIT, _TGID = bytes_3(312000), bytes_3(312100), bytes_3(3100)


def _obp_call(w, obp, call_type, dst, sid):
    """Send a whole call into an OBP system's real receive path, as it arrives on
    the wire: 53 bytes of DMRD plus the HMAC."""
    sys_ = harness.bridge.systems[obp]
    frames = [(harness._FT_DATA_SYNC, harness._VHEAD)]
    frames += [(harness._FT_VOICE, b) for b in range(6)]
    frames += [(harness._FT_DATA_SYNC, harness._VTERM)]
    for seq, (ft, dv) in enumerate(frames):
        data = harness.mk_dmrd(seq, _SRC, dst, bytes_4(312000), 1, call_type,
                               ft, dv, sid)[:53]
        mac = hmac_new(sys_._config['PASSPHRASE'], data, sha1).digest()
        sys_.datagram_received(data + mac, sys_._config['TARGET_SOCK'])
        w.clock.tick(0.06)


class _Transport:
    def __init__(self):
        self.sent = []

    def sendto(self, data, addr):
        self.sent.append(data)


class TestOBPIngress(unittest.TestCase):

    def assertHBP(self, pkts):
        self.assertEqual(len(pkts), 8, 'not every frame was forwarded')
        self.assertEqual({len(p) for p in pkts}, {55})
        self.assertEqual({p[53:55] for p in pkts}, {b'\x00\x00'})

    def test_group_to_hbp_is_55_bytes(self):
        w = harness.World({'B': [_member('OBP-1', 1, 3100), _member('SERVER-1', 1, 3100)]})
        _obp_call(w, 'OBP-1', 'group', _TGID, b'\x00\x00\x02\x01')
        self.assertHBP(w.emitted_to('SERVER-1'))

    def test_unit_to_hbp_is_55_bytes(self):
        w = harness.World({}, unit_systems=['OBP-1', 'SERVER-1'])
        w.seed_unit_map(_DST_UNIT, 'SERVER-1')
        _obp_call(w, 'OBP-1', 'unit', _DST_UNIT, b'\x00\x00\x02\x02')
        self.assertHBP(w.emitted_to('SERVER-1'))


class TestOBPEgress(unittest.TestCase):

    def test_trailer_stripped_before_hmac(self):
        w = harness.World({}, extra_systems=['OBP-1'])
        obp = harness.bridge.systems['OBP-1']
        obp.transport = _Transport()
        pkt = harness.mk_dmrd(0, _SRC, _TGID, bytes_4(312000), 1, 'group',
                              harness._FT_VOICE, 0, b'\x00\x00\x02\x03', ber=4, rssi=80)
        hblink.OPENBRIDGE.send_system(obp, pkt)    # the real one, not the harness capture
        (sent,) = obp.transport.sent
        self.assertEqual(len(sent), 53 + 20)
        body = sent[:53]
        self.assertEqual(sent[53:], hmac_new(obp._config['PASSPHRASE'], body, sha1).digest())


if __name__ == '__main__':
    unittest.main()
