# -*- coding: utf-8 -*-
"""
_bouquet_sids.py - stable assignment of SIDs (service IDs) to the channels of the userbouquet.

Picons in Enigma2 are looked up by the service ref (1_0_1_<SID>_<TID>_<ONID>_<NS>_0_0_0.png).
The framework computes the SID as sid_start + channel['id'] and the addon gave the
CHANNEL NUMBER from Tvheadend as 'id' (or the sequence number for channels without a
number). When a channel was inserted into the middle of the list in Tvheadend and the
others were renumbered (or the channels had no numbers at all), all channels after it
got a new SID. The picon files on disk stayed named by the OLD SIDs - and since the
download skips existing files, channel X showed the logo of the channel that had its
SID before. "Refresh picons" didn't fix it, because it deleted nothing.

Solution: a SID is assigned to a channel ONCE and remembered in a persistent map
(data_path('bouquet_sids.json')) by the channel identity in Tvheadend, not by its
position/number:

    * key = canonical channel ID: in HTTP mode the uuid is a 32-character hex, in
        HTSP mode 'uuid' = channelId (short uuid = the first 4 bytes of the uuid as a
        little-endian uint32 & 0x7FFFFFFF, see idnode_get_short_uuid in
        tvheadend/src/idnode.c). Both forms are converted to the same number, so
        switching HTTP <-> HTSP doesn't change the SID.
    * first initialisation (no map yet): the CURRENT ids (channel numbers) are
        taken over, so existing installations keep their service refs (favourites,
        timers, blacklist). The caller gets the `seeded` flag and does a one-time
        full picon refresh, because the picons on disk may already have been
        shifted.
    * a new channel gets a SID from crc32(key) in the range 1..0xFFF0, on a
        collision it moves linearly to the first free one. Assigned SIDs NEVER
        change while they exist in the map.
    * the range is limited to 0xFFF0, because the framework uses
        (sid_start + id) % 0xFFFF for the bouquet, but sid_start + id WITHOUT the
        modulo for the EPG (enigmaepg.py, xmlepg.py) - a bigger id would break the EPG matching.

The map is saved atomically (tmp + rename). Entries of channels no longer on the
server are kept (they hold their SID) - they are small and prevent another channel
from getting the SID after a channel disappears temporarily.
"""
from __future__ import absolute_import, unicode_literals

import json
import os
import struct
import threading
import zlib

from ._paths import data_path

_SIDS_FILE = 'bouquet_sids.json'
_SID_MIN = 1
_SID_MAX = 0xFFF0          # inclusive; see the docstring (EPG without modulo)
_SID_SPAN = _SID_MAX - _SID_MIN + 1


def canonical_channel_key(uuid):
	"""Converts the channel uuid (HTTP hex or HTSP channelId) to the canonical string
	used as the map key. Unknown formats are returned as they are."""
	s = (uuid or '').strip()
	if not s:
		return ''
	if s.isdigit():
		return s
	hex_part = s.replace('-', '')
	if len(hex_part) == 32:
		try:
			raw = bytes(bytearray.fromhex(hex_part[:8]))
			short = struct.unpack('<I', raw)[0] & 0x7FFFFFFF
			return str(short)
		except Exception:
			pass
	return s


def _hash_sid(key):
	return _SID_MIN + (zlib.crc32(key.encode('utf-8')) & 0xFFFFFFFF) % _SID_SPAN


class StableSidMap(object):
	"""Persistent map canonical key -> SID id (int)."""

	def __init__(self, path=None, log=None):
		self.path = path or data_path(_SIDS_FILE)
		self._log = log or (lambda m: None)
		self.map = {}
		self.used = set()
		self.seeded = False      # True = the map was created just now
		self.dirty = False
		# load_channel_list runs from two threads at once too (framework loop +
		# manual action) - get/save are therefore under a lock
		self._lock = threading.Lock()
		self._load()

	# ------------------------------------------------------------------
	def _load(self):
		if not os.path.isfile(self.path):
			self.seeded = True
			return
		try:
			with open(self.path, 'r') as f:
				data = json.load(f)
			raw = data.get('sids') if isinstance(data, dict) else None
			if not isinstance(raw, dict):
				raise ValueError('bad format')
			for k, v in raw.items():
				try:
					v = int(v)
				except Exception:
					continue
				if _SID_MIN <= v <= _SID_MAX and v not in self.used:
					self.map[str(k)] = v
					self.used.add(v)
		except Exception as e:
			self._log('bouquet_sids: cannot read %s (%s) — starting fresh' % (self.path, e))
			self.map = {}
			self.used = set()
			self.seeded = True

	def save(self):
		"""Atomic write (tmp + fsync + rename). Returns True when the map is on disk
		(even when there was nothing to save)."""
		with self._lock:
			if not self.dirty:
				return True
			snapshot = dict(self.map)
			tmp = self.path + '.tmp'
			try:
				with open(tmp, 'w') as f:
					json.dump({'version': 1, 'sids': snapshot}, f, sort_keys=True)
					f.flush()
					os.fsync(f.fileno())
				os.rename(tmp, self.path)
				self.dirty = False
				# after the first save we are no longer in "seed" mode - further new
				# channels get a hash SID, not their number
				self.seeded = False
				return True
			except Exception as e:
				self._log('bouquet_sids: cannot write %s: %s' % (self.path, e))
				try:
					os.remove(tmp)
				except Exception:
					pass
				return False

	# ------------------------------------------------------------------
	def _alloc(self, key):
		sid = _hash_sid(key)
		for _ in range(_SID_SPAN):
			if sid not in self.used:
				return sid
			sid = sid + 1 if sid < _SID_MAX else _SID_MIN
		raise RuntimeError('bouquet_sids: SID space exhausted')

	def get(self, uuid, seed_id=None):
		"""Returns a stable SID id for the channel. When the channel has no entry yet:
		on the first initialisation of the map (seeded) and a free seed_id the seed_id
		is taken over (continuity with the former scheme), otherwise a hash is assigned."""
		key = canonical_channel_key(uuid)
		if not key:
			return None
		with self._lock:
			sid = self.map.get(key)
			if sid is not None:
				return sid
			if (self.seeded and seed_id is not None
					and _SID_MIN <= int(seed_id) <= _SID_MAX
					and int(seed_id) not in self.used):
				sid = int(seed_id)
			else:
				sid = self._alloc(key)
			self.map[key] = sid
			self.used.add(sid)
			self.dirty = True
			return sid

	def __len__(self):
		return len(self.map)
