# -*- coding: utf-8 -*-
"""
Watched-history storage for TvheadendContentProvider.

Pure module-level functions without a dependency on the provider instance. Tracks
opened DVR recordings, the resume position and the "fully watched" marker. The
state is a persistent JSON in the data dir.

Compatibility: Python 2.7 + Python 3.x
"""

from __future__ import absolute_import, unicode_literals, print_function

import io
import os
import time

from ._common import pstate_of

# Persistent JSON storage of the "recently watched" history with resume position
# + duration tracking.
# The plugin tracks which DVR entries the user opened, when, and where the playback
# stopped - so it can continue from the last position and show a star marker at
# already watched recordings in the archive listing.
#
# Structure:
#   {'<entry_uuid>': {
#       'ts':          <epoch>,    # when the entry was last opened
#       'title':       '...',
#       'subtitle':    '...',
#       'channelname': '...',
#       'start_real':  <epoch>,
#       'position':    <int seconds>,  # where the playback stopped
#       'duration':    <int seconds>,  # total length
#     }, ...}
#
# For old entries (without position/duration) the fields are added on the first
# save and missing keys return None - no data is dropped, no migration step is
# needed.
#
# Limit: the 50 newest entries (FIFO discard). The state survives an E2 restart.
# The file (watched_history.json) and its in-memory cache belong to the configuration
# profile - all functions take the profile state (provider.pstate) as the last argument.
_WATCHED_HISTORY_MAX = 50

# thresholds:
#   _WATCHED_MARK_PCT - at >=80 % watched show the star in the listing
#   _WATCHED_AUTO_CLEAR_DEFAULT_PCT - at >=95 % auto-clear the position (the film
#     is finished, the next play starts from the beginning, but the marker stays)
_WATCHED_MARK_PCT = 80
_WATCHED_AUTO_CLEAR_DEFAULT_PCT = 95

# In-memory cache over the JSON file.
# Without it the file was opened and parsed on EVERY call. When the archive is
# rendered, _append_watch_markers() calls _is_fully_watched() and
# _get_watched_position() for every item - 2 disk reads + 2x json.load per
# recording. With a 300 item list that was 600 JSON parses per menu opening,
# which is noticeable on a weak box.
# The cache is invalidated by the mtime + size of the file, so a change made by
# another process still shows up.


def _load_watched_history(pst=None):
	"""Loads the watched history JSON. Returns an empty dict on error."""
	pst = pst or pstate_of(None)
	_WATCHED_HISTORY_PATH = pst.watched_history_path
	_CACHE = pst.watched_cache
	try:
		import json
		try:
			st = os.stat(_WATCHED_HISTORY_PATH)
			sig = (st.st_mtime, st.st_size)
		except OSError:
			_CACHE['stat'] = None
			_CACHE['data'] = None
			return {}
		if _CACHE['stat'] == sig and isinstance(_CACHE['data'], dict):
			return _CACHE['data']
		with io.open(_WATCHED_HISTORY_PATH, 'r', encoding='utf-8') as f:
			data = json.load(f)
		if not isinstance(data, dict):
			return {}
		_CACHE['stat'] = sig
		_CACHE['data'] = data
		return data
	except Exception:
		return {}


def _save_watched_history(history, pst=None):
	"""Atomic write of the watched history JSON. Silent fail (the TVH plugin must
	not report errors of the tracking - it is a side feature)."""
	pst = pst or pstate_of(None)
	_WATCHED_HISTORY_PATH = pst.watched_history_path
	_CACHE = pst.watched_cache
	try:
		import json
		tmp = _WATCHED_HISTORY_PATH + '.tmp'
		# the text is encoded explicitly - on Python 2 a plain file write fails on titles
		# with diacritics and the record would silently not be saved
		data = json.dumps(history, ensure_ascii=False)
		if isinstance(data, bytes):
			data = data.decode('utf-8')
		with io.open(tmp, 'w', encoding='utf-8') as f:
			f.write(data)
		if hasattr(os, 'replace'):
			os.replace(tmp, _WATCHED_HISTORY_PATH)
		else:
			if os.path.exists(_WATCHED_HISTORY_PATH):
				os.remove(_WATCHED_HISTORY_PATH)
			os.rename(tmp, _WATCHED_HISTORY_PATH)
		# keep the cache in sync with the written state (otherwise the next read
		# would return the old content until the mtime changes).
		try:
			st = os.stat(_WATCHED_HISTORY_PATH)
			_CACHE['stat'] = (st.st_mtime, st.st_size)
			_CACHE['data'] = history
		except OSError:
			_CACHE['stat'] = None
			_CACHE['data'] = None
	except Exception:
		_CACHE['stat'] = None
		_CACHE['data'] = None


def _track_watched(entry, pst=None):
	"""Writes the DVR entry into the watched history. Called from play_dvr() on
	every opening of a recording.

	Idempotent - when the entry is already in the history, only the timestamp is
	updated (and the existing position/duration recorded at the previous end of
	playback is kept). Limit: the 50 newest; older ones are removed on save when
	the dict exceeds the limit.
	"""
	uuid = entry.get('uuid')
	if not uuid:
		return
	try:
		history = _load_watched_history(pst)
		# forward-compatible: keep the existing position/duration if any
		existing = history.get(uuid, {}) if isinstance(history.get(uuid), dict) else {}
		history[uuid] = {
			'ts': int(time.time()),
			'title': entry.get('disp_title') or '',
			'subtitle': entry.get('disp_subtitle') or '',
			'channelname': entry.get('channelname') or '',
			'start_real': entry.get('start_real') or 0,
			# keep the previous resume position, None when there is
			# none
			'position': existing.get('position'),
			'duration': existing.get('duration'),
		}
		# trim to the _WATCHED_HISTORY_MAX newest
		if len(history) > _WATCHED_HISTORY_MAX:
			sorted_items = sorted(history.items(),
			                      key=lambda kv: kv[1].get('ts', 0),
			                      reverse=True)
			history = dict(sorted_items[:_WATCHED_HISTORY_MAX])
		_save_watched_history(history, pst)
	except Exception:
		pass


def _get_watched_position(uuid, pst=None):
	"""Returns (position, duration) for the entry, or (None, None) when the entry
	isn't in the history or has no recorded position. Position and duration are
	in seconds (int) or None.
	"""
	if not uuid:
		return (None, None)
	try:
		history = _load_watched_history(pst)
		rec = history.get(uuid)
		if not isinstance(rec, dict):
			return (None, None)
		return (rec.get('position'), rec.get('duration'))
	except Exception:
		return (None, None)


def _set_watched_position(entry, position, duration, pst=None):
	"""Writes the resume position for the entry. Called from the stats() handler
	on the end/next playback event.

	Auto-clear semantics: when the position exceeds _WATCHED_AUTO_CLEAR_DEFAULT_PCT
	of the duration, the position is reset (the film is finished, no point resuming
	the last 5 % of credits). The marker in the listing stays because it is above
	the _WATCHED_MARK_PCT threshold.

	Position-only persist (no title/subtitle update) - that is done by
	_track_watched on the play_dvr() opening.
	"""
	uuid = entry.get('uuid') if isinstance(entry, dict) else None
	if not uuid:
		return
	try:
		pos = int(position) if position else 0
		dur = int(duration) if duration else 0
	except (TypeError, ValueError):
		return
	try:
		history = _load_watched_history(pst)
		rec = history.get(uuid)
		if not isinstance(rec, dict):
			# the entry wasn't in the history - create a minimal record so the next
			# play knows a resume position exists.
			rec = {
				'ts': int(time.time()),
				'title': entry.get('disp_title') or '',
				'subtitle': entry.get('disp_subtitle') or '',
				'channelname': entry.get('channelname') or '',
				'start_real': entry.get('start_real') or 0,
			}
			history[uuid] = rec
		# auto-clear at >= 95 % (film finished) - position 0, but the duration is
		# kept so that _is_fully_watched can return True and the marker in the
		# listing is shown.
		if dur > 0 and pos >= (dur * _WATCHED_AUTO_CLEAR_DEFAULT_PCT) // 100:
			rec['position'] = 0
		else:
			rec['position'] = pos
		rec['duration'] = dur if dur > 0 else rec.get('duration')
		# update the timestamp so the entry surfaces in recently_watched
		rec['ts'] = int(time.time())
		_save_watched_history(history, pst)
	except Exception:
		pass


def _is_fully_watched(uuid, pst=None):
	"""Returns True when the entry has a position or duration indicating it was
	watched above the _WATCHED_MARK_PCT (default 80 %) threshold - used for the
	star marker in the listing.

	Special case: when position == 0 but duration > 0 (auto-cleared after 95 %),
	the entry is considered watched too (the marker is shown).
	"""
	if not uuid:
		return False
	try:
		history = _load_watched_history(pst)
		rec = history.get(uuid)
		if not isinstance(rec, dict):
			return False
		pos = rec.get('position')
		dur = rec.get('duration')
		if not dur or dur <= 0:
			return False
		# auto-cleared (95 %+) -> show the marker
		if pos == 0 and rec.get('ts'):
			# heuristic: position==0 and a record with duration exists -> it was
			# auto-cleared (so it reached 95 %+). True positive.
			# (old entries have no duration; this is reached only when the playback
			# was recorded in the current format.)
			return True
		if pos is None:
			return False
		return pos >= (dur * _WATCHED_MARK_PCT) // 100
	except Exception:
		return False
