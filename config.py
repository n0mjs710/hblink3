#!/usr/bin/env python
#
###############################################################################
#   Copyright (C) 2016-2018 Cortney T. Buffington, N0MJS <n0mjs@me.com>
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
This module generates the configuration data structure for hblink.py and
assoicated programs that use it. It has been seaparated into a different
module so as to keep hblink.py easeier to navigate. This file only needs
updated if the items in the main configuraiton file (usually hblink.cfg)
change.

IPv6 support contributed by Dan Srebnick, K2IE <k2ie@k2ie.net>
'''

import configparser
import sys
import const

from socket import getaddrinfo

# Does anybody read this stuff? There's a PEP somewhere that says I should do this.
__author__     = 'Cortney T. Buffington, N0MJS'
__copyright__  = 'Copyright (c) 2016-2018 Cortney T. Buffington, N0MJS and the K0USY Group'
__credits__    = 'Colin Durbridge, G4EML, Steve Zingman, N4IRS; Mike Zingman, N4IRR; Jonathan Naylor, G4KLX; Hans Barthen, DL5DI; Torsten Shultze, DG1HT'
__license__    = 'GNU GPLv3'
__maintainer__ = 'Cort Buffington, N0MJS'
__email__      = 'n0mjs@me.com'

# Processing of ALS goes here. It's separated from the acl_build function because this
# code is hblink config-file format specific, and acl_build is abstracted
def process_acls(_config):
    # Global registration ACL
    _config['GLOBAL']['REG_ACL'] = acl_build(_config['GLOBAL']['REG_ACL'], const.PEER_MAX)

    # Global subscriber and TGID ACLs
    for acl in ['SUB_ACL', 'TG1_ACL', 'TG2_ACL']:
        _config['GLOBAL'][acl] = acl_build(_config['GLOBAL'][acl], const.ID_MAX)

    # System level ACLs
    for system in _config['SYSTEMS']:
        # Registration ACLs (which make no sense for outbound systems)
        if _config['SYSTEMS'][system]['MODE'] == 'SERVER':
            _config['SYSTEMS'][system]['REG_ACL'] = acl_build(_config['SYSTEMS'][system]['REG_ACL'], const.PEER_MAX)

        # Subscriber and TGID ACLs (valid for all system types)
        for acl in ['SUB_ACL', 'TG1_ACL', 'TG2_ACL']:
            _config['SYSTEMS'][system][acl] = acl_build(_config['SYSTEMS'][system][acl], const.ID_MAX)

# Merge a list of (start, end) ranges into a minimal sorted list of disjoint
# ranges. Required so acl_check can locate a match with a single bisect.
def merge_ranges(_ranges):
    merged = []
    for start, end in sorted(_ranges):
        if merged and start <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged

# Create an access control list that is programatically usable from human readable.
# Single IDs go in a set (O(1) membership); ranges are merged and split into
# parallel sorted (starts, ends) tuples so acl_check can bisect them (O(log n)).
# ORIGINAL:  'DENY:1-5,3120101,3120124'
# PROCESSED: (False, frozenset({3120101, 3120124}), (1,), (5,))
def acl_build(_acl, _max):
    if not _acl:
        return (True, frozenset(), (const.ID_MIN,), (_max,))

    singles = set()
    ranges = []
    sections = _acl.split(':')

    action = (sections[0] == 'PERMIT')

    for entry in sections[1].split(','):
        if entry == 'ALL':
            ranges = [(const.ID_MIN, _max)]
            singles = set()
            break

        elif '-' in entry:
            start,end = entry.split('-')
            start,end = int(start), int(end)
            if (const.ID_MIN <= start <= _max) or (const.ID_MIN <= end <= _max):
                ranges.append((start, end))
            else:
                sys.exit('ACL CREATION ERROR, VALUE OUT OF RANGE ({} - {})IN RANGE-BASED ENTRY: {}'.format(const.ID_MIN, _max, entry))
        else:
            id = int(entry)
            if (const.ID_MIN <= id <= _max):
                singles.add(id)
            else:
                 sys.exit('ACL CREATION ERROR, VALUE OUT OF RANGE ({} - {}) IN SINGLE ID ENTRY: {}'.format(const.ID_MIN, _max, entry))

    merged = merge_ranges(ranges)
    starts = tuple(r[0] for r in merged)
    ends = tuple(r[1] for r in merged)
    return (action, frozenset(singles), starts, ends)

# Read the optional XLX_MODULE field for an OUTBOUND system. Presence of this
# field is what marks a system as an XLX reflector connection -- there is no
# separate mode or boolean, because XLX's DMR interface *is* the homebrew protocol
# and needs no special handling beyond one link packet at connect.
#
# Returns the module letter as an uppercase str, or '' if the system is not XLX.
# Note that a stock xlxd is built with NB_OF_MODULES = 10 (modules A-J); asking for
# a module the reflector does not have produces no link and no error message of any
# kind, so the value is validated here for form only.
# RPTC config blob field encoders, for a system in OUTBOUND mode (where HBlink3
# is the client sending the blob). Padding per DMRGateway's config-blob sprintf
#   "%-8.8s%09u%09u%02u%02u%8.8s%9.9s%03d%-20.20s%-19.19s%c%-124.124s%-40.40s%-40.40s":
# text left-justified/space, numerics right-justified/zero, lat-long
# right-justified/space. Never NUL -- a server slices the blob positionally, so
# NUL padding connects but leaves NULs in fields consumers read as text.
# Overlong values truncate to the field width, as the ".N" precision does.

def _pad_text(_value, _width):
    """Left-justified, space-filled -- "%-N.Ns" (callsign, location, url, ...)."""
    return bytes(_value, 'utf-8')[:_width].ljust(_width)

def _pad_num(_value, _width):
    """Right-justified, zero-filled -- "%0Nu" (frequencies, power, cc, height)."""
    return bytes(_value, 'utf-8')[:_width].rjust(_width, b'0')

def _pad_decimal(_value, _width):
    """Right-justified, space-filled -- "%N.Ns" (latitude, longitude)."""
    return bytes(_value, 'utf-8')[:_width].rjust(_width)

def _parse_xlx_module(_config, _section):
    if not _config.has_option(_section, 'XLX_MODULE'):
        return ''
    _module = _config.get(_section, 'XLX_MODULE').strip().upper()
    if not _module:
        return ''
    if len(_module) != 1 or not ('A' <= _module <= 'Z'):
        sys.exit('XLX CONFIGURATION ERROR: XLX_MODULE for system "{}" must be a single '
                 'letter A-Z, got "{}". Module numbers (4001-4026) are not accepted -- '
                 'the talkgroup is derived from the letter.'.format(_section, _module))
    return _module

# The XLX fields as the pre-2026 HBlink spelled them: MODE: XLXPEER and a numeric
# XLXMODULE. An unknown option is otherwise ignored, so a migrated stanza would log
# in normally and never send a link, leaving the system connected with no module.
def _reject_legacy_xlx(_config, _section):
    if _config.has_option(_section, 'XLXMODULE') or _config.get(_section, 'MODE') == 'XLXPEER':
        sys.exit('XLX CONFIGURATION ERROR: system "{}" uses the old XLX settings. MODE: XLXPEER '
                 'and XLXMODULE are no longer read. Use MODE: OUTBOUND and XLX_MODULE with the '
                 'module letter (XLXMODULE: 4004 is XLX_MODULE: D), and map the system to a bridge '
                 'in XLX_BRIDGES in rules.py. See hblink-SAMPLE.cfg.'.format(_section))

# Checks on an XLX system that need its finished config.
#
# XLX_MODULE is only meaningful on an OUTBOUND system: it is a client-side link
# sent to an upstream reflector. Catch it on any other mode rather than silently
# ignoring it, since a misplaced field would otherwise look like it took effect.
#
# LOOSE must be True. xlxd's RPTACK carries no radio ID, so strict validation resets
# the login after RPTK -- by which point xlxd has already added the client, and it
# shows on the reflector as connected with no module.
#
# RADIO_ID is the source of the link call, and a DMRD source field is 3 bytes. A
# larger ID (a 9-digit ID with an ESSID) cannot be sent. Shortening it would not
# help, since xlxd looks up the login ID exactly as given in its DMR ID database.
XLX_RADIO_ID_MAX = 0xFFFFFF

def _validate_xlx_systems(_systems):
    for _system, _sysconfig in _systems.items():
        if not _sysconfig.get('XLX_MODULE'):
            continue
        if _sysconfig['MODE'] != 'OUTBOUND':
            sys.exit('XLX CONFIGURATION ERROR: system "{}" is MODE {} but sets XLX_MODULE. '
                     'XLX connections must be MODE: OUTBOUND.'.format(_system, _sysconfig['MODE']))
        if not _sysconfig['LOOSE']:
            sys.exit('XLX CONFIGURATION ERROR: system "{}" sets XLX_MODULE but has LOOSE: False. '
                     'xlxd\'s login replies carry no radio ID, so XLX connections must use '
                     'LOOSE: True.'.format(_system))
        _radio_id = int.from_bytes(_sysconfig['RADIO_ID'], 'big')
        if _radio_id > XLX_RADIO_ID_MAX:
            sys.exit('XLX CONFIGURATION ERROR: RADIO_ID {} for system "{}" is too large; the '
                     'maximum is {}. Use the registered DMR ID without an ESSID suffix.'
                     .format(_radio_id, _system, XLX_RADIO_ID_MAX))

OBP_PASSPHRASE_MAX = 80

def _parse_obp_passphrase(_config, _section):
    _passphrase = _config.get(_section, 'PASSPHRASE')
    if len(_passphrase) > OBP_PASSPHRASE_MAX:
        sys.exit('OPENBRIDGE CONFIGURATION ERROR: PASSPHRASE for system "{}" is {} characters; '
                 'the maximum is {}.'.format(_section, len(_passphrase), OBP_PASSPHRASE_MAX))
    return bytes(_passphrase, 'utf-8')

# LOGIN on a SERVER system: how its repeaters log in. HBP (the default) is the
# homebrew login: RPTL, a salted SHA256 of PASSPHRASE in RPTK, RPTC, then RPTPING.
# DMRC accepts MMDVMHost's DMRGateway link instead: an unauthenticated "DMRC"
# config packet every 10 s and nothing else. It has no password and no challenge,
# so it is discouraged; see CONFIGURING.md. A system is one or the other, never
# both, so repeaters that log in with a password never share a system with
# repeaters that do not.
LOGIN_TYPES = ('HBP', 'DMRC')

def _parse_login(_config, _section):
    _mode = _config.get(_section, 'MODE')
    if not _config.has_option(_section, 'LOGIN'):
        return 'HBP'
    _login = _config.get(_section, 'LOGIN').strip().upper()
    if _mode != 'SERVER':
        sys.exit('CONFIGURATION ERROR: system "{}" is MODE {} but sets LOGIN. LOGIN is only '
                 'read on a MODE: SERVER system.'.format(_section, _mode))
    if _login not in LOGIN_TYPES:
        sys.exit('CONFIGURATION ERROR: LOGIN for system "{}" is "{}"; it must be HBP or DMRC.'
                 .format(_section, _config.get(_section, 'LOGIN')))
    return _login

# True when a built REG_ACL is a PERMIT list that names peers, rather than one that
# admits every peer ID (PERMIT:ALL, an empty ACL) or a DENY list, which admits
# every ID it does not name.
def reg_acl_names_peers(_acl):
    _action, _singles, _starts, _ends = _acl
    return _action and not (_starts == (const.ID_MIN,) and _ends == (const.PEER_MAX,))

def build_config(_config_file):
    config = configparser.ConfigParser()

    if not config.read(_config_file):
        sys.exit('Configuration file \''+_config_file+'\' is not a valid configuration file! Exiting...')        

    CONFIG = {}
    CONFIG['GLOBAL'] = {}
    CONFIG['REPORTS'] = {}
    CONFIG['LOGGER'] = {}
    CONFIG['ALIASES'] = {}
    CONFIG['SYSTEMS'] = {}

    try:
        for section in config.sections():
            if section == 'GLOBAL':
                CONFIG['GLOBAL'].update({
                    'PATH': config.get(section, 'PATH'),
                    'PING_TIME': config.getint(section, 'PING_TIME'),
                    'MAX_MISSED': config.getint(section, 'MAX_MISSED'),
                    # Chronic connectivity: report a repeater's ping loss over the
                    # last PING_LOSS_WINDOW minutes (clamped 1..60), and flag it on
                    # the dashboard at/above PING_LOSS_WARN percent. Optional; sane
                    # defaults keep existing configs working.
                    'PING_LOSS_WINDOW': min(60, max(1, config.getint(section, 'PING_LOSS_WINDOW', fallback=5))),
                    'PING_LOSS_WARN': max(0, config.getint(section, 'PING_LOSS_WARN', fallback=5)),
                    'USE_ACL': config.get(section, 'USE_ACL'),
                    'REG_ACL': config.get(section, 'REG_ACL'),
                    'SUB_ACL': config.get(section, 'SUB_ACL'),
                    'TG1_ACL': config.get(section, 'TGID_TS1_ACL'),
                    'TG2_ACL': config.get(section, 'TGID_TS2_ACL')
                })

            elif section == 'REPORTS':
                CONFIG['REPORTS'].update({
                    'REPORT': config.getboolean(section, 'REPORT'),
                    'REPORT_INTERVAL': config.getint(section, 'REPORT_INTERVAL'),
                    'REPORT_PORT': config.getint(section, 'REPORT_PORT'),
                    'REPORT_CLIENTS': config.get(section, 'REPORT_CLIENTS').split(','),
                    # Reporting transport: 'tcp' (default, dashboard may be remote)
                    # or 'unix' (same-box dashboard via REPORT_SOCKET path). Optional.
                    'REPORT_TRANSPORT': config.get(section, 'REPORT_TRANSPORT', fallback='tcp').strip().lower(),
                    'REPORT_SOCKET': config.get(section, 'REPORT_SOCKET', fallback='').strip(),
                })

            elif section == 'LOGGER':
                CONFIG['LOGGER'].update({
                    'LOG_FILE': config.get(section, 'LOG_FILE'),
                    'LOG_HANDLERS': config.get(section, 'LOG_HANDLERS'),
                    'LOG_LEVEL': config.get(section, 'LOG_LEVEL'),
                    'LOG_NAME': config.get(section, 'LOG_NAME')
                })
                if not CONFIG['LOGGER']['LOG_FILE']:
                    CONFIG['LOGGER']['LOG_FILE'] = '/dev/null'

            elif section == 'ALIASES':
                CONFIG['ALIASES'].update({
                    'USE_ALIASES': config.getboolean(section, 'USE_ALIASES', fallback=False),
                    'TRY_DOWNLOAD': config.getboolean(section, 'TRY_DOWNLOAD'),
                    'PATH': config.get(section, 'PATH'),
                    'PEER_FILE': config.get(section, 'PEER_FILE'),
                    'SUBSCRIBER_FILE': config.get(section, 'SUBSCRIBER_FILE'),
                    'TGID_FILE': config.get(section, 'TGID_FILE'),
                    'PEER_URL': config.get(section, 'PEER_URL'),
                    'SUBSCRIBER_URL': config.get(section, 'SUBSCRIBER_URL'),
                    'STALE_TIME': config.getint(section, 'STALE_DAYS') * 86400,
                })

            elif config.getboolean(section, 'ENABLED'):
                _reject_legacy_xlx(config, section)
                _login = _parse_login(config, section)
                if config.get(section, 'MODE') == 'OUTBOUND':
                    CONFIG['SYSTEMS'].update({section: {
                        'MODE': config.get(section, 'MODE'),
                        'ENABLED': config.getboolean(section, 'ENABLED'),
                        'LOOSE': config.getboolean(section, 'LOOSE'),
                        'IP': getaddrinfo(config.get(section, 'IP'), 0)[0][4][0],
                        'PORT': config.getint(section, 'PORT'),
                        'SERVER_SOCKADDR': getaddrinfo(config.get(section, 'SERVER_IP'), config.getint(section, 'SERVER_PORT'), proto=17)[0][4],
                        'SERVER_IP': getaddrinfo(config.get(section, 'SERVER_IP'), 0)[0][4][0],
                        'SERVER_PORT': config.getint(section, 'SERVER_PORT'),
                        'PASSPHRASE': bytes(config.get(section, 'PASSPHRASE'), 'utf-8'),
                        # Padding per DMRGateway; see _pad_* above.
                        'CALLSIGN': _pad_text(config.get(section, 'CALLSIGN'), 8),
                        'RADIO_ID': config.getint(section, 'RADIO_ID').to_bytes(4, 'big'),
                        'RX_FREQ': _pad_num(config.get(section, 'RX_FREQ'), 9),
                        'TX_FREQ': _pad_num(config.get(section, 'TX_FREQ'), 9),
                        'TX_POWER': _pad_num(config.get(section, 'TX_POWER'), 2),
                        'COLORCODE': _pad_num(config.get(section, 'COLORCODE'), 2),
                        'LATITUDE': _pad_decimal(config.get(section, 'LATITUDE'), 8),
                        'LONGITUDE': _pad_decimal(config.get(section, 'LONGITUDE'), 9),
                        'HEIGHT': _pad_num(config.get(section, 'HEIGHT'), 3),
                        'LOCATION': _pad_text(config.get(section, 'LOCATION'), 20),
                        'DESCRIPTION': _pad_text(config.get(section, 'DESCRIPTION'), 19),
                        'SLOTS': bytes(config.get(section, 'SLOTS'), 'utf-8'),
                        'URL': _pad_text(config.get(section, 'URL'), 124),
                        'SOFTWARE_ID': _pad_text(config.get(section, 'SOFTWARE_ID'), 40),
                        'PACKAGE_ID': _pad_text(config.get(section, 'PACKAGE_ID'), 40),
                        'GROUP_HANGTIME': config.getint(section, 'GROUP_HANGTIME'),
                        'OPTIONS': bytes(config.get(section, 'OPTIONS'), 'utf-8'),
                        'XLX_MODULE': _parse_xlx_module(config, section),
                        'USE_ACL': config.getboolean(section, 'USE_ACL'),
                        'SUB_ACL': config.get(section, 'SUB_ACL'),
                        'TG1_ACL': config.get(section, 'TGID_TS1_ACL'),
                        'TG2_ACL': config.get(section, 'TGID_TS2_ACL')
                    }})
                    CONFIG['SYSTEMS'][section].update({'STATS': {
                        'CONNECTION': 'NO',             # NO, RTPL_SENT, AUTHENTICATED, CONFIG-SENT, YES 
                        'CONNECTED': None,
                        'PINGS_SENT': 0,
                        'PINGS_ACKD': 0,
                        'NUM_OUTSTANDING': 0,
                        'PING_OUTSTANDING': False,
                        'LAST_PING_TX_TIME': 0,
                        'LAST_PING_ACK_TIME': 0,
                    }})

                elif config.get(section, 'MODE') == 'SERVER':
                    CONFIG['SYSTEMS'].update({section: {
                        'MODE': config.get(section, 'MODE'),
                        'ENABLED': config.getboolean(section, 'ENABLED'),
                        'REPEAT': config.getboolean(section, 'REPEAT'),
                        'MAX_REPEATERS': config.getint(section, 'MAX_REPEATERS'),
                        'IP': getaddrinfo(config.get(section, 'IP'), 0)[0][4][0],
                        'PORT': config.getint(section, 'PORT'),
                        'LOGIN': _login,
                        # Not used by a LOGIN: DMRC system, so it may be left out there.
                        'PASSPHRASE': bytes(config.get(section, 'PASSPHRASE', fallback='') if _login == 'DMRC'
                                            else config.get(section, 'PASSPHRASE'), 'utf-8'),
                        'GROUP_HANGTIME': config.getint(section, 'GROUP_HANGTIME'),
                        'USE_ACL': config.getboolean(section, 'USE_ACL'),
                        'REG_ACL': config.get(section, 'REG_ACL'),
                        'SUB_ACL': config.get(section, 'SUB_ACL'),
                        'TG1_ACL': config.get(section, 'TGID_TS1_ACL'),
                        'TG2_ACL': config.get(section, 'TGID_TS2_ACL')
                    }})
                    CONFIG['SYSTEMS'][section].update({'REPEATERS': {}})
                    
                elif config.get(section, 'MODE') == 'OPENBRIDGE':
                    CONFIG['SYSTEMS'].update({section: {
                        'MODE': config.get(section, 'MODE'),
                        'ENABLED': config.getboolean(section, 'ENABLED'),
                        'NETWORK_ID': config.getint(section, 'NETWORK_ID').to_bytes(4, 'big'),
                        'IP': getaddrinfo(config.get(section, 'IP'), 0)[0][4][0],
                        'PORT': config.getint(section, 'PORT'),
                        'PASSPHRASE': _parse_obp_passphrase(config, section),
                        'TARGET_SOCK': ( getaddrinfo(config.get(section, 'TARGET_IP'), 0)[0][4][0], config.getint(section, 'TARGET_PORT') ),
                        'TARGET_IP': getaddrinfo(config.get(section, 'TARGET_IP'), 0)[0][4][0],
                        'TARGET_PORT': config.getint(section, 'TARGET_PORT'),
                        'PRESERVE_SOURCE_PEER': config.getboolean(section, 'PRESERVE_SOURCE_PEER', fallback=False),
                        'USE_ACL': config.getboolean(section, 'USE_ACL'),
                        'SUB_ACL': config.get(section, 'SUB_ACL'),
                        'TG1_ACL': config.get(section, 'TGID_ACL'),
                        'TG2_ACL': 'PERMIT:ALL'
                    }})
                    
    
    except configparser.Error as err:
        sys.exit('Error processing configuration file -- {}'.format(err))

    _validate_xlx_systems(CONFIG['SYSTEMS'])

    process_acls(CONFIG)

    return CONFIG

# Used to run this file direclty and print the config,
# which might be useful for debugging
if __name__ == '__main__':
    import sys
    import os
    import argparse
    from pprint import pprint
    from dmr_utils3.utils import int_id
    
    # Change the current directory to the location of the application
    os.chdir(os.path.dirname(os.path.realpath(sys.argv[0])))

    # CLI argument parser - handles picking up the config file from the command line, and sending a "help" message
    parser = argparse.ArgumentParser()
    parser.add_argument('-c', '--config', action='store', dest='CONFIG_FILE', help='/full/path/to/config.file (usually hblink.cfg)')
    cli_args = parser.parse_args()


    # Ensure we have a path for the config file, if one wasn't specified, then use the execution directory
    if not cli_args.CONFIG_FILE:
        cli_args.CONFIG_FILE = os.path.dirname(os.path.abspath(__file__))+'/hblink.cfg'
    
    CONFIG = build_config(cli_args.CONFIG_FILE)
    pprint(CONFIG)
    
    from bisect import bisect_right
    def acl_check(_id, _acl):
        id = int_id(_id)
        action, singles, starts, ends = _acl
        if id in singles:
            return action
        i = bisect_right(starts, id) - 1
        if i >= 0 and id <= ends[i]:
            return action
        return not action
        
    print(acl_check(b'\x00\x01\x37', CONFIG['GLOBAL']['TG1_ACL']))
