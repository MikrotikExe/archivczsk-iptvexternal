# -*- coding: utf-8 -*-
"""
m3u_sids.py - stable assignment of SIDs (service IDs) to the channels of the M3U userbouquet.

Picons in Enigma2 are looked up by the service ref (1_0_1_<SID>_<TSID>_<ONID>_0_0_0_0.png).
The SID of a channel used to be its SEQUENCE NUMBER in the playlist (global index over
all categories). When the provider inserted a channel into the middle of the playlist,
all channels after it got a new SID - and with it the picon of their predecessor,
because a file with that name was already on disk and the download skipped existing
files. Favourites, timers and the EPG cache bound to the old ref broke as well.

Solution (the same design as _bouquet_sids.py in plugin.video.tvheadend):
a SID is assigned to a channel ONCE and remembered in a persistent map
(data_path('m3u_sids.json')) by the channel identity, not by its position:

    * primary identity = stream URL (url_key): the whole URL including the query,
        with ONLY the transient auth parameters removed (auth, token, ticket,
        password, pass, sig, expires) and the userinfo `user:pass@`; the fragment
        is dropped. Other query parameters stay - playlists without tvg-id often
        distinguish channels by the query string only
        (`/stream?id=1`, `?id=2`, ...).
    * tvg-id is an ALIAS: the SID lookup for a channel goes in the order
            (a) 'url:'+url_key            - when in the map
            (b) 'id:'+tvg-id              - when the tvg-id exists, isn't shared by
                                                                            several different url_keys in this
                                                                            playlist (HD/SD variant) and is in the map
                                                                            (the channel changed its URL)
            (c) assignment of a new SID.
        On assignment the SID is ALWAYS stored under 'url:' and under 'id:' only when
        the tvg-id isn't shared. A channel without tvg-id and without URL (shouldn't
        exist - without a URL it doesn't get into the list) falls back to 'name:'.
        The same stream (same url_key) in several categories shares the SID on
        purpose - the refs differ in the TSID/ONID of the category.
    * first initialisation (no map yet): the CURRENT sequence numbers are taken
        over, so existing installations keep their service refs (favourites,
        timers). The only exception: the same stream listed twice in the playlist
        (two categories) gets the SID of the first occurrence on the second one,
        not its sequence number. The caller gets the `seeded` flag and does a
        one-time full picon reset, because the picons on disk may already have
        been shifted.
    * a new channel gets a SID from crc32(key) in the range 1..0xFFF0, on a
        collision it moves linearly to the first free one. Assigned SIDs NEVER
        change while they exist in the map. There is one map for all categories,
        so a SID is unique across the whole bouquet.
    * together with the SIDs the (TSID, ONID) pairs of the categories that were
        ever in the playlist are remembered - wipe_picons() can delete the picons
        of categories no longer in the playlist by them.

The map is saved atomically (tmp + fsync + rename). Entries of channels no longer
in the playlist are kept (they hold their SID) - they are small and prevent
another channel from getting the SID after a channel disappears temporarily.

Python 2.7 + Python 3.x compatible.
"""
from __future__ import absolute_import, unicode_literals

import json
import os
import threading
import zlib

try:
	from ._paths import data_path
except (ValueError, ImportError):
	from _paths import data_path

try:
	from urllib.parse import urlsplit
except ImportError:
	from urlparse import urlsplit

_SIDS_FILE = 'm3u_sids.json'
_SID_MIN = 1
_SID_MAX = 0xFFF0          # inclusive; hex has at most 4 characters, reserve for markers
_SID_SPAN = _SID_MAX - _SID_MIN + 1


# query parameters ignored in the stream identity (they rotate)
_VOLATILE_QUERY_KEYS = ('auth', 'token', 'ticket', 'password', 'pass',
                        'sig', 'expires')


def url_key(url):
	"""Stream identity: the whole URL without the transient auth parameters,
	without userinfo and without the fragment. Other query parameters (and their
	order) are kept."""
	u = (url or '').strip()
	if not u:
		return ''
	u = u.split('#', 1)[0]
	try:
		p = urlsplit(u)
	except Exception:
		return u
	if not (p.scheme and p.netloc):
		return u
	netloc = p.netloc
	if '@' in netloc:
		netloc = netloc.rsplit('@', 1)[1]
	kept = []
	for part in (p.query or '').split('&'):
		if not part:
			continue
		name = part.split('=', 1)[0].strip().lower()
		if name in _VOLATILE_QUERY_KEYS:
			continue
		kept.append(part)
	out = '{}://{}{}'.format(p.scheme.lower(), netloc, p.path)
	if kept:
		out += '?' + '&'.join(kept)
	return out


def channel_key(channel):
	"""Primary channel key: 'url:'+url_key, with a missing URL
	'name:'+name (see the module docstring)."""
	uk = url_key(channel.get('url'))
	if uk:
		return 'url:' + uk
	name = (channel.get('name') or '').strip()
	if name:
		return 'name:' + name
	return ''


def shared_tvg_ids(channels):
	"""Returns the set of tvg-ids used by several DIFFERENT url_keys in the
	playlist (HD/SD variant with the same EPG id). For those the 'id:' alias
	is neither used nor stored."""
	keys_by_id = {}
	for ch in channels:
		tvg = (ch.get('tvg_id') or '').strip()
		if not tvg:
			continue
		keys_by_id.setdefault(tvg, set()).add(url_key(ch.get('url')))
	return set(t for t, keys in keys_by_id.items() if len(keys) > 1)


def _hash_sid(key):
	return _SID_MIN + (zlib.crc32(key.encode('utf-8')) & 0xFFFFFFFF) % _SID_SPAN


class StableSidMap(object):
	"""Persistent map channel key -> SID (int) + list of the (TSID, ONID) pairs
	of the categories that were ever in the playlist."""

	def __init__(self, path=None, log=None):
		self.path = path or data_path(_SIDS_FILE)
		self._log = log or (lambda m: None)
		self.map = {}
		self.used = set()
		self.categories = []     # list of (tsid_hex, onid_hex)
		self.seeded = False      # True = the map was created just now (not on disk)
		self.dirty = False
		# write_bouquet may run from the refresh thread and from a manual action -
		# get/save are therefore under a lock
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
				# keep the key as text (on Py2 str() would fail on non-ASCII);
				# several keys may point to the same SID ('url:' + 'id:' alias)
				if _SID_MIN <= v <= _SID_MAX:
					self.map[k] = v
					self.used.add(v)
			for pair in (data.get('categories') or []):
				try:
					t, o = str(pair[0]).upper(), str(pair[1]).upper()
				except Exception:
					continue
				if (t, o) not in self.categories:
					self.categories.append((t, o))
		except Exception as e:
			self._log('m3u_sids: cannot read %s (%s) — starting fresh' % (self.path, e))
			self.map = {}
			self.used = set()
			self.categories = []
			self.seeded = True

	def save(self):
		"""Atomic write (tmp + fsync + rename). Returns True when the map is on disk
		(even when there was nothing to save), False when the write failed."""
		with self._lock:
			if not self.dirty:
				return True
			snapshot = dict(self.map)
			cats = [list(p) for p in self.categories]
			tmp = self.path + '.tmp'
			try:
				with open(tmp, 'w') as f:
					json.dump({'version': 2, 'sids': snapshot, 'categories': cats},
					          f, sort_keys=True)
					f.flush()
					os.fsync(f.fileno())
				os.rename(tmp, self.path)
				self.dirty = False
				# after the first save we are no longer in "seed" mode - further new
				# channels get a hash SID, not their sequence number
				self.seeded = False
				return True
			except Exception as e:
				self._log('m3u_sids: cannot write %s: %s' % (self.path, e))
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
		raise RuntimeError('m3u_sids: SID space exhausted')

	def _alloc_or_seed(self, key, seed_id):
		"""Assigns a SID for a new key (under the lock): on the first initialisation
		of the map (seeded) and a free seed_id the seed_id is taken over (continuity
		with the former scheme), otherwise a hash."""
		if (self.seeded and seed_id is not None
				and _SID_MIN <= int(seed_id) <= _SID_MAX
				and int(seed_id) not in self.used):
			return int(seed_id)
		return self._alloc(key)

	def get(self, key, seed_id=None):
		"""Returns a stable SID for a single key (without the alias logic)."""
		if not key:
			return None
		with self._lock:
			sid = self.map.get(key)
			if sid is None:
				sid = self._alloc_or_seed(key, seed_id)
				self.map[key] = sid
				self.used.add(sid)
				self.dirty = True
			return sid

	def sid_for_channel(self, channel, shared_ids=(), seed_id=None):
		"""Returns a stable SID for the channel in the order (a) url (b) tvg-id alias
		(c) assignment - see the module docstring. `shared_ids` = the result of
		shared_tvg_ids() for the current playlist."""
		primary = channel_key(channel)
		if not primary:
			return None
		tvg = (channel.get('tvg_id') or '').strip()
		id_key = ('id:' + tvg) if (tvg and tvg not in shared_ids) else None
		with self._lock:
			sid = self.map.get(primary)
			if sid is None and id_key is not None:
				# the channel changed its URL - take the SID over via the tvg-id alias
				sid = self.map.get(id_key)
			if sid is None:
				sid = self._alloc_or_seed(primary, seed_id)
				self.used.add(sid)
			changed = False
			if self.map.get(primary) != sid:
				self.map[primary] = sid
				changed = True
			if id_key is not None and self.map.get(id_key) != sid:
				# alias only when no other channel has it yet (otherwise it would be
				# "stolen" - a tvg-id shared across runs)
				if id_key not in self.map:
					self.map[id_key] = sid
					changed = True
			if changed:
				self.dirty = True
			return sid

	def remember_category(self, tsid_hex, onid_hex):
		"""Remembers the (TSID, ONID) pair of a category - for a later wipe of picons
		of categories no longer in the playlist too."""
		pair = (str(tsid_hex).upper(), str(onid_hex).upper())
		with self._lock:
			if pair not in self.categories:
				self.categories.append(pair)
				self.dirty = True

	def category_pairs(self):
		with self._lock:
			return list(self.categories)

	def __len__(self):
		return len(self.map)


def load_known_category_pairs(path=None, log=None):
	"""Helper for the cleanup without a writer instance: returns the (TSID, ONID)
	pairs remembered in m3u_sids.json (or [] when the map doesn't exist)."""
	try:
		return StableSidMap(path=path, log=log).category_pairs()
	except Exception:
		return []
