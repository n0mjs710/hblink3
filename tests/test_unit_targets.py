#!/usr/bin/env python
#
# Regression test: UNIT gates private (unit) calls on every system type. A system
# not in UNIT originates none: routerHBP always refused them, but routerOBP passed
# them on to unit_received, whose flood list did list(UNIT).remove(self._system)
# and raised ValueError for a call to a subscriber not yet in UNIT_MAP.
#
# Run from the repo root:   venv/bin/python -m unittest discover -s tests

import os
import sys
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(_HERE))
sys.path.insert(0, _HERE)

from dmr_utils3.utils import bytes_3, bytes_4
import harness

_KW = dict(rf_src=bytes_3(312000), dst=bytes_3(312100), peer=bytes_4(312000), slot=1)


class TestUnitGate(unittest.TestCase):

    def _call(self, src, unit, sid, seed=None):
        w = harness.World({}, unit_systems=unit, extra_systems=[src])
        if seed:
            w.seed_unit_map(_KW['dst'], seed)
        w.feed_unit_header(src, stream_id=sid, **_KW)
        return w

    def test_obp_outside_unit_is_refused(self):
        # 312100 not in UNIT_MAP: this is the case that raised ValueError.
        w = self._call('OBP-1', ['SERVER-1', 'SERVER-2'], b'\x00\x00\x03\x01')
        self.assertEqual(w.drain(), [])

    def test_obp_outside_unit_refused_for_known_subscriber(self):
        w = self._call('OBP-1', ['SERVER-1', 'SERVER-2'], b'\x00\x00\x03\x02', seed='SERVER-1')
        self.assertEqual(w.drain(), [])

    def test_hbp_outside_unit_is_refused(self):
        w = self._call('SERVER-1', ['SERVER-2', 'OBP-1'], b'\x00\x00\x03\x03')
        self.assertEqual(w.drain(), [])

    def test_obp_in_unit_floods_others(self):
        w = self._call('OBP-1', ['OBP-1', 'SERVER-1', 'SERVER-2'], b'\x00\x00\x03\x04')
        self.assertTrue(w.emitted_to('SERVER-1'))
        self.assertTrue(w.emitted_to('SERVER-2'))
        self.assertEqual(w.emitted_to('OBP-1'), [])

    def test_hbp_in_unit_floods_others(self):
        w = self._call('SERVER-1', ['SERVER-1', 'SERVER-2', 'OBP-1'], b'\x00\x00\x03\x05')
        self.assertTrue(w.emitted_to('SERVER-2'))
        self.assertTrue(w.emitted_to('OBP-1'))
        self.assertEqual(w.emitted_to('SERVER-1'), [])


if __name__ == '__main__':
    unittest.main()
