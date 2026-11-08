# -*- coding: utf-8 -*-
"""
Shared module-level things for TvheadendContentProvider and its mixins.

Constants, process-wide state (login cache, watchdog, fast-recovery, DVR cache,
stamps) and small free helper functions. provider.py and the individual mixins
import what they need from here -> no circular import and the state stays a real
singleton.
Compatibility: Python 2.7 + Python 3.x
"""

from __future__ import absolute_import, unicode_literals, print_function

import os
import time
from datetime import datetime

from tools_archivczsk.string_utils import strip_accents
from ._paths import data_path


# the plugin writes its images to /tmp/archivczsk_tvheadend_img (pointing at
# another addon's cache meant the cleanup never deleted anything and /tmp kept
# growing on boxes running nonstop). The image cache stays in /tmp
# (regenerable data).
_POSTER_CACHE_DIR   = "/tmp/archivczsk_tvheadend_img"
_POSTER_CLEAN_STAMP = data_path("tvh_poster_clean.stamp")
_POSTER_TTL_DAYS    = 7

# the bouquet/EPG export isn't started on every silent login (e.g. from the HTTP handler)
_EXPORT_TRIGGER_STAMP   = data_path("tvh_exports_trigger.stamp")
_EXPORT_TRIGGER_TTL_SEC = 1800  # 30 min

# DVR entries cache - uses tools_archivczsk ExpiringLRUCache.
# tools.archivczsk is a guaranteed dependency (addon.xml), no fallback needed.
from tools_archivczsk.cache import ExpiringLRUCache as _ExpiringLRUCache
_DVR_CACHE = _ExpiringLRUCache(1, default_timeout=600)

# bouquet auto-refresh stamp
_BOUQUET_REFRESH_STAMP = data_path("tvh_bouquet_refresh.stamp")

# no EPG inject stamp - the framework triggers the EPG inject automatically
# via the bgservice loop.




# TTL cache for _check_tvh_silent() - prevents N requests/sec to /api/serverinfo
# while navigating the menu.
# Asymmetric TTL - a positive check 30s (less GUI lag), a negative one only 5s
# (fast recovery after a TVH transient failure). A common 30s meant that when
# TVH failed on 1 request, the plugin claimed it was offline for 30 more
# seconds even though it had recovered meanwhile.
# 'reason' tracking: distinguishes 'not_configured' (missing credentials)
# vs 'unreachable' (filled, but the API call failed) -> root() shows a
# different error message.
_TVH_LOGIN_CACHE_TTL_OK   = 30
_TVH_LOGIN_CACHE_TTL_FAIL = 5
_TVH_LOGIN_CACHE = {'ts': 0, 'ok': False, 'reason': None, 'last_error': ''}

# global watchdog timer state - holds the reference so the GC doesn't drop it
_WATCHDOG_STATE = {'timer': None, 'last_state': None, 'started': False}
_WATCHDOG_INTERVAL_MS = 5 * 60 * 1000  # 5 minutes

# fast-recovery poll state. When _check_tvh_silent detects a failure, a
# background thread starts that tries the TVH check every 10 seconds (max 30
# attempts = 5 minutes). When TVH comes up, the cache silently switches back
# to ok=True - the next user navigation sees a working plugin without a manual
# retry.
# _FAST_RECOVERY_LOCK protects against a race condition when 2+ threads (e.g. a
# watchdog tick + user navigation) call _maybe_start_fast_recovery_poll at once -
# otherwise both could pass the `if not running` check and start 2 parallel
# poll loops.
import threading as _threading_for_state
_FAST_RECOVERY_STATE = {'running': False, 'thread': None}
_FAST_RECOVERY_LOCK = _threading_for_state.Lock()
_FAST_RECOVERY_INTERVAL_SEC = 10
_FAST_RECOVERY_MAX_ATTEMPTS = 30   # 30 x 10s = 5 minutes


# --------------------------------------------------------------------------
# Helper functions
# --------------------------------------------------------------------------

def _maybe_cleanup_poster_cache():
	"""Cleans the old poster cache - at most once per _POSTER_TTL_DAYS days.

	Rules:
	    - deletes ONLY files with the 'imagecache_' prefix (the plugin's icons),
	        not other files that may be there (.stamp, .lock etc.)
	    - skips files fresher than the TTL
	    - skips '.tmp' downloads in progress, so a running picon worker isn't broken
	"""
	try:
		if not os.path.isdir(_POSTER_CACHE_DIR):
			return
		now = int(time.time())
		ttl = int(_POSTER_TTL_DAYS) * 24 * 3600
		last = 0
		try:
			last = int(os.path.getmtime(_POSTER_CLEAN_STAMP))
		except Exception:
			pass
		if last and (now - last) < ttl:
			return
		removed = 0
		for fn in os.listdir(_POSTER_CACHE_DIR):
			# safety filters: delete only our own cached icons
			if not fn.startswith('imagecache_'):
				continue
			if fn.endswith('.tmp'):
				continue  # download in progress
			fp = os.path.join(_POSTER_CACHE_DIR, fn)
			try:
				if os.path.isfile(fp) and (now - int(os.path.getmtime(fp))) >= ttl:
					os.remove(fp)
					removed += 1
			except Exception:
				pass
		try:
			with open(_POSTER_CLEAN_STAMP, 'w') as f:
				f.write(str(now))
		except Exception:
			pass
		# no log call here - this is a module-level function without self.
	except Exception:
		pass


def _get_dvr_finished_cached(tvh):
	"""Returns the DVR recordings. Caches only a NON-EMPTY result (TTL by
	_DVR_CACHE = 10 min). After expiry the next opening loads a fresh DVR
	including new recordings. An empty result isn't cached (so it is retried
	until the prefetch finishes)."""
	try:
		if _DVR_CACHE is not None:
			cached = _DVR_CACHE.get('dvr')
			if cached:
				return cached
	except Exception:
		pass
	try:
		result = tvh.get_dvr_finished()
	except Exception:
		return []
	try:
		if _DVR_CACHE is not None and result:
			_DVR_CACHE.put('dvr', result)
	except Exception:
		pass
	return result or []


# ============================================================================
# DVR classification with subgenres and a multi-level heuristic.
# ============================================================================
# Goal: instead of drilling through channel -> date -> recording offer genre
# navigation. The classification is done on the client from the fields TVH
# sends in the DVR entries.
#
# Applied signals (in order of priority):
#   1) channel-based hint   - channel name (kids channel = kids, sport = sport, ...)
#                              prevails over content_type because channel
#                              brands are more reliable than EIT meta.
#   2) series detection     - "X/Y" in the subtitle (25/31), "(N)" suffix in
#                              the title where N isn't a year, or the keyword
#                              "series"/"episode" in the description.
#   3) content_type fixed   - DVB EIT main category (top nibble of the genre byte):
#                              ct=2->News, ct=4->Sport, ct=5->Kids, etc.
#   4) keyword fallback     - for ct=0/11 (undefined) the description + title go
#                              through Czech/Slovak genre keywords.
#
# Subgenres (only for Movies + Series):
#   - DVB genre low nibble (when available) - primary signal
#   - keyword scan in description + title     - secondary signal
#   - 'Other' when nothing matched             - fallback
#
# Cache: the same 60s TTL as the DVR cache.

# The whole classification logic (categories, subcategories, regex patterns,
# channel hints, keyword fallback, IMDb integration) lives in classifier.py;
# the provider imports its public API.



def _norm_name(s):
	# uses tools_archivczsk `strip_accents` directly.
	if not s:
		return ''
	return strip_accents(s).lower()


def _ts(e):
	try:
		return int(e.get('start_real') or e.get('start') or 0)
	except Exception:
		return 0


def _date_key_from_ts(ts):
	return datetime.fromtimestamp(int(ts)).strftime('%Y-%m-%d')


def _tag_sort_key(tag):
	for k in ('index', 'sort_index', 'sortIndex', 'order', 'num'):
		v = tag.get(k)
		if v is None:
			continue
		try:
			return int(v)
		except Exception:
			pass
	return 999999


# --------------------------------------------------------------------------
# Provider
# --------------------------------------------------------------------------
