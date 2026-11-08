# -*- coding: utf-8 -*-
"""
M3URefreshManager - high-level orchestrator that runs the full
fetch -> parse -> apply mapping -> write bouquet -> picons -> epgimport
pipeline. Designed to be called from addon.py either on demand (menu)
or via an eTimer at a configured refresh interval.

Python 2.7 + Python 3.x compatible.
"""

from __future__ import absolute_import, unicode_literals, print_function

import os
import io
import sys
import gzip
import time
import threading

try:
	import lzma  # Py3
except ImportError:
	try:
		from backports import lzma
	except ImportError:
		lzma = None

try:
	from .m3u_provider import M3UProvider, mask_url
	from .m3u_bouquet import M3UBouquetWriter, cleanup_m3u_bouquet, \
		DEFAULT_BOUQUET_DIR, DEFAULT_PICON_DIR, DEFAULT_EPGIMPORT_DIR, \
		M3U_BOUQUET_PREFIX, \
		build_url_to_sref_from_bouquet
	from .m3u_mapping import M3UMappingOverride
	try:
		from .m3u_tvh_enricher import enrich_with_tvh, derive_tvh_xmltv_url, \
			looks_like_tvh_playlist
	except ImportError:
		enrich_with_tvh = None
		derive_tvh_xmltv_url = None
		looks_like_tvh_playlist = None
	try:
		from .m3u_epg_injector import inject_epg_into_enigma
	except ImportError:
		inject_epg_into_enigma = None
	try:
		from .m3u_tvh_auth import (parse_tvh_url, build_token_client_from_url,
		                            fetch_tvh_tags_via_url)
	except ImportError:
		parse_tvh_url = None
		build_token_client_from_url = None
		fetch_tvh_tags_via_url = None
except (ValueError, ImportError):
	# Standalone import (test or scripted use outside the plugin package)
	from m3u_provider import M3UProvider, mask_url
	from m3u_bouquet import M3UBouquetWriter, cleanup_m3u_bouquet, \
		DEFAULT_BOUQUET_DIR, DEFAULT_PICON_DIR, DEFAULT_EPGIMPORT_DIR, \
		M3U_BOUQUET_PREFIX, \
		build_url_to_sref_from_bouquet
	from m3u_mapping import M3UMappingOverride
	try:
		from m3u_tvh_enricher import enrich_with_tvh, derive_tvh_xmltv_url, \
			looks_like_tvh_playlist
	except ImportError:
		enrich_with_tvh = None
		derive_tvh_xmltv_url = None
		looks_like_tvh_playlist = None
	try:
		from m3u_epg_injector import inject_epg_into_enigma
	except ImportError:
		inject_epg_into_enigma = None
	try:
		from m3u_tvh_auth import (parse_tvh_url, build_token_client_from_url,
		                          fetch_tvh_tags_via_url)
	except ImportError:
		parse_tvh_url = None
		build_token_client_from_url = None
		fetch_tvh_tags_via_url = None


try:
	# persistent data dir helper
	from ._paths import data_path
except (ValueError, ImportError):
	from _paths import data_path


_PY2 = sys.version_info[0] < 3

# stamps in the persistent data dir (not in /tmp - they survive a reboot)
_STAMP_FILE = data_path('m3u_last_refresh.stamp')
# separate stamp for the EPG injection (analogous to _EPG_INJECT_STAMP in the TVH
# bouquet.py). Written after every successful direct injection - whether via
# refresh_now() or inject_epg_only().
_EPG_INJECT_STAMP_M3U = data_path('m3u_epg_inject.stamp')
_LOCK = threading.Lock()

# after a failed playlist download (the box booted before the network was up) the
# refresh is retried in _RETRY_DELAY seconds, at most _RETRY_MAX times in a row -
# after that only the periodic scheduler.
_RETRY_DELAY = 300
_RETRY_MAX = 3
# start time of this process - fallback for _boot_time()
_PROCESS_START = time.time()


def _stamp_age(path):
	"""Age of the stamp file in seconds or None when it doesn't exist."""
	try:
		return max(0, time.time() - os.path.getmtime(path))
	except Exception:
		return None


def _boot_time():
	"""Unix time of the box start (/proc/uptime); without it the process start time.
	Used by refresh_due() for interval 0 = "once after start"."""
	try:
		with open('/proc/uptime', 'r') as f:
			up = float(f.read().split()[0])
		return time.time() - up
	except Exception:
		return _PROCESS_START


class M3URefreshManager(object):
	"""
	Orchestrates an end-to-end refresh of the M3U source.

	settings dict expected keys (all values may also be str-typed):
	    enable_m3u_source        bool
	    m3u_url                  str
	    m3u_epg_url              str
	    m3u_service_type         str        '1' / '4097' / '5001' / '5002'
	    m3u_bouquet_name         str
	    m3u_refresh_interval     int        seconds (0 = manual only)
	    m3u_epg_inject_interval  int        seconds (0 = disabled)
	    m3u_picons_from_logo     bool
	    enable_radio_bouquet     bool
	    m3u_use_mapping          bool
	    m3u_mapping_file         str        path to override XML

	The paths (bouquet dir, picon dir, epgimport dir) are the DEFAULT_* constants
	in m3u_bouquet.py - the `m3u_bouquet_dir`/`m3u_picon_dir`/`m3u_epgimport_dir`
	settings were read, but never defined in settings.xml.
	"""

	def __init__(self, settings_getter, log=None, tvh_client=None,
	             translate=None):
		"""
		settings_getter: callable(key, default=None) -> value
		  (so caller can pass any framework-specific accessor)
		log: print-like callable
		tvh_client: optional Tvheadend instance (from tvheadend.py).
		  If provided, M3U channels whose URLs point to TVH will be
		  enriched with TVH tags (for group-title) and UUIDs (for tvg-id).
		translate: callable(msgid) -> localised string (framework `_`)
		"""
		self._get = settings_getter
		self.log = log or (lambda *a, **k: None)
		self._tvh = tvh_client
		self._translate = translate
		self._timer = None          # periodic bouquet refresh
		self._epg_timer = None      # periodic EPG inject
		self._stop = False
		# hook for the delayed retry - the provider puts the bgservice.run_delayed
		# wrapper here: callable(delay_seconds, fn)
		self.run_delayed = None
		self._retry_pending = False
		self._retry_count = 0
		# manual action "full picon reset" - the flag is consumed by the next
		# _do_refresh (the wipe runs under _LOCK, not in parallel with the
		# download)
		self._picon_wipe_requested = False
		# state flags around _LOCK (under _flag_lock):
		#   _refresh_pending  - a refresh waits for the lock or runs (concurrent
		#                       refresh REQUESTS merge into one)
		#   _refresh_again    - a request that must run (full picon reset) came
		#                       during a running refresh - it runs once more
		#                       after it finishes
		#   _cleanup_pending  - a cleanup came while the lock was taken; the lock
		#                       holder performs it after its work
		self._flag_lock = threading.Lock()
		self._refresh_pending = False
		self._refresh_again = False
		self._cleanup_pending = False

	# ------------------ Helper accessors ------------------

	def _bool(self, key, default=False):
		v = self._get(key, default)
		if isinstance(v, bool):
			return v
		# on Py2 the settings give `unicode`, not `str`
		if isinstance(v, (str, type(u''))):
			return v.strip().lower() in ('1', 'true', 'yes', 'on')
		return bool(v)

	def _str(self, key, default=''):
		v = self._get(key, default)
		return '' if v is None else str(v).strip()

	def _int(self, key, default=0):
		try:
			return int(self._get(key, default))
		except (TypeError, ValueError):
			return default

	def _bouquet_paths(self):
		tv = os.path.join(DEFAULT_BOUQUET_DIR,
		                  'userbouquet.{}.tv'.format(M3U_BOUQUET_PREFIX))
		radio = os.path.join(DEFAULT_BOUQUET_DIR,
		                     'userbouquet.{}.radio'.format(M3U_BOUQUET_PREFIX))
		return tv, radio

	# ------------------ Public API ------------------

	def is_enabled(self):
		return self._bool('enable_m3u_source', False)

	def can_run(self):
		return self.is_enabled() and bool(self._str('m3u_url'))

	def set_tvh_client(self, tvh_client):
		"""After a change of the M3U URL the token client is derived again."""
		self._tvh = tvh_client

	def refresh_due(self):
		"""Boot cooldown. True when a refresh should run: the stamp is missing, the
		bouquet files are missing, or the stamp is older than m3u_refresh_interval.
		Previously login() started a refresh on every start regardless of when the
		last one ran.

		Interval 0 ("Disabled") = no periodic refresh, but ONCE AFTER EVERY START
		of the box: due when the stamp is older than the box start time.
		"""
		if not self.can_run():
			return False
		age = _stamp_age(_STAMP_FILE)
		if age is None:
			return True
		tv, radio = self._bouquet_paths()
		if not (os.path.isfile(tv) or os.path.isfile(radio)):
			return True
		interval = self._int('m3u_refresh_interval', 0)
		if interval <= 0:
			try:
				return os.path.getmtime(_STAMP_FILE) < _boot_time()
			except Exception:
				return True
		return age >= interval

	def refresh_now(self, is_retry=False, follow_up=False):
		"""
		Run a refresh synchronously. Safe to call from a manager thread or
		eTimer callback.

		Waits for _LOCK BLOCKING - when the lock is held by an EPG-only inject (the
		24h refresh and the 4h tick meet once a day), the refresh is no longer lost
		for 24 h. Only concurrent refresh REQUESTS merge (_refresh_pending): the second
		one returns False; with follow_up=True (full picon reset) it runs once more
		after the current refresh finishes. is_retry=False resets the counter of
		delayed attempts (timer/manual action = a new start).
		"""
		with self._flag_lock:
			if self._refresh_pending:
				if follow_up:
					self._refresh_again = True
					self.log('[M3U-mgr] refresh in progress — another one queued')
				else:
					self.log('[M3U-mgr] refresh already in progress, skipping')
				return False
			self._refresh_pending = True
			if not is_retry:
				self._retry_count = 0
		_LOCK.acquire()
		try:
			return self._do_refresh()
		finally:
			try:
				self._run_pending_cleanup()
			except Exception:
				pass
			try:
				_LOCK.release()
			except Exception:
				pass
			with self._flag_lock:
				self._refresh_pending = False
				again = self._refresh_again
				self._refresh_again = False
			if again:
				self.refresh_async(follow_up=True)

	def refresh_async(self, is_retry=False, follow_up=False):
		"""Fire-and-forget refresh on a background thread."""
		t = threading.Thread(target=self.refresh_now, name='M3URefresh',
		                     kwargs={'is_retry': is_retry, 'follow_up': follow_up})
		t.daemon = True
		t.start()
		return t

	def full_picon_refresh(self):
		"""Manual action - deletes ALL picons of the addon (including categories no
		longer in the playlist) and starts a refresh that downloads them again. The
		wipe is done by the writer inside the refresh (under _LOCK); if another refresh
		is running right now, it runs right after it (follow_up)."""
		if not self.can_run():
			return False
		self._picon_wipe_requested = True
		self.refresh_async(follow_up=True)
		return True

	def _cleanup_locked(self):
		"""The cleanup itself - call ONLY with _LOCK held."""
		# cancel the timers only when the export is disabled; on a manual "Remove M3U
		# bouquet" with the export enabled the periodic refresh keeps running
		# (previously it was never restored after a manual cleanup)
		if not self.can_run():
			self.cancel_all()
		try:
			# the prefix isn't a configurable setting any more - hardcoded
			stats = cleanup_m3u_bouquet(
				bouquet_prefix=M3U_BOUQUET_PREFIX,
				bouquet_dir=DEFAULT_BOUQUET_DIR,
				epgimport_dir=DEFAULT_EPGIMPORT_DIR,
				picon_dir=DEFAULT_PICON_DIR,
				log=self.log,
			)
			self.log('[M3U-mgr] cleanup done: %s' % stats)
			return stats
		except Exception as e:
			self.log('[M3U-mgr] cleanup failed: %s' % e)
			return None

	def _run_pending_cleanup(self):
		"""The _LOCK holder (refresh / inject) performs the cleanup that came
		during its work."""
		with self._flag_lock:
			pending = self._cleanup_pending
			self._cleanup_pending = False
		if pending:
			self.log('[M3U-mgr] running deferred cleanup')
			self._cleanup_locked()

	def cleanup(self):
		"""
		Remove generated bouquet + epgimport files + picons. Called when
		user disables M3U source in settings or from the manual action.
		Idempotent: safe to call repeatedly.

		Runs under _LOCK - otherwise a running refresh (writer.run) could recreate
		the files right after they were deleted. Does NOT wait (it is called from
		the GUI thread too): when the lock is taken, _cleanup_pending is set and the
		lock holder performs the cleanup right after its work (the refresh also
		re-checks can_run() before writing). It then returns {'deferred': True}.
		"""
		acquired = _LOCK.acquire(False)
		if not acquired:
			with self._flag_lock:
				self._cleanup_pending = True
			if not self.can_run():
				self.cancel_all()
			self.log('[M3U-mgr] cleanup: refresh/inject running — deferred '
			         'until it finishes')
			return {'deferred': True}
		try:
			with self._flag_lock:
				self._cleanup_pending = False
			return self._cleanup_locked()
		finally:
			try:
				_LOCK.release()
			except Exception:
				pass

	# ------------------ Core ------------------

	def _derive_epg_url(self, provider):
		"""Auto-derive EPG URL from TVH if user did not set one explicitly.

		It is derived ONLY when the parsed playlist really looks like TVH
		(looks_like_tvh_playlist) - is_tvh_url matches any URL with /playlist/
		/stream/ /api/, so /xmltv/channels used to be tried on foreign IPTV
		servers too. The token client returns the URL including the auth token
		(_url_with_creds)."""
		epg_url = self._str('m3u_epg_url')
		if epg_url or not self._bool('m3u_enrich_from_tvh', True):
			return epg_url
		channels = provider.get_all_channels()
		if looks_like_tvh_playlist is not None and not looks_like_tvh_playlist(channels):
			return ''

		# Path 1: primary TVH client (full credentials / auth token)
		if self._tvh is not None and derive_tvh_xmltv_url is not None:
			try:
				epg_url = derive_tvh_xmltv_url(self._tvh, channels) or ''
			except Exception:
				epg_url = ''

		# Path 2: derive directly from M3U URL using auth token
		# (works even without TVH credentials in plugin settings)
		if not epg_url and parse_tvh_url is not None:
			base, token = parse_tvh_url(self._str('m3u_url'))
			if base:
				epg_url = base + '/xmltv/channels'
				if token:
					epg_url += '?auth=' + token

		if epg_url:
			self.log('[M3U-mgr] auto-using TVH XMLTV: %s' % mask_url(epg_url))
		return epg_url

	def _schedule_retry(self, reason):
		"""One-shot delayed retry after a failed fetch."""
		if self._retry_pending:
			return
		if self._retry_count >= _RETRY_MAX:
			self.log('[M3U-mgr] %s — retry limit (%d) reached, waiting for '
			         'periodic refresh' % (reason, _RETRY_MAX))
			return
		self._retry_count += 1
		self._retry_pending = True

		def _fire():
			self._retry_pending = False
			if self.can_run():
				self.refresh_async(is_retry=True)

		try:
			if callable(self.run_delayed):
				self.run_delayed(_RETRY_DELAY, _fire)
			else:
				t = threading.Timer(_RETRY_DELAY, _fire)
				t.daemon = True
				t.start()
			self.log('[M3U-mgr] %s — retry %d/%d in %ds'
			         % (reason, self._retry_count, _RETRY_MAX, _RETRY_DELAY))
		except Exception as e:
			self._retry_pending = False
			self.log('[M3U-mgr] cannot schedule retry: %s' % e)

	def _do_refresh(self):
		if not self.can_run():
			self.log('[M3U-mgr] disabled or URL empty, skipping')
			return False

		start = time.time()

		provider = M3UProvider(
			m3u_url=self._str('m3u_url'),
			epg_url='',
			log=self.log,
		)
		try:
			provider.fetch_and_parse(fetch_epg=False)
		except Exception as e:
			self.log('[M3U-mgr] fetch/parse failed: %s' % e)
			self._schedule_retry('playlist fetch failed')
			return False

		# an empty playlist (0 channels) must not delete the existing bouquet -
		# behave like a failed fetch
		if provider.channel_count() == 0:
			self.log('[M3U-mgr] playlist parsed but contains 0 channels — '
			         'keeping existing bouquet')
			self._schedule_retry('empty playlist')
			return False
		self._retry_count = 0

		# EPG URL (explicit or derived from TVH) - only after the playlist is parsed
		epg_url = self._derive_epg_url(provider)
		if epg_url:
			provider.fetch_epg(epg_url)

		# Enrich M3U channels from TVH API (fills tags=group, uuid=tvg-id, icon)
		if (enrich_with_tvh is not None
		        and self._bool('m3u_enrich_from_tvh', True)
		        and (looks_like_tvh_playlist is None
		             or looks_like_tvh_playlist(provider.get_all_channels()))):

			# Try primary TVH client first (uses host/username/password from settings)
			tvh_client = self._tvh
			primary_ok = False
			if tvh_client is not None:
				try:
					tvh_client.check_login()
					primary_ok = True
				except Exception:
					primary_ok = False

			# Fallback: derive token-only client from M3U URL auth=<token>
			if not primary_ok and build_token_client_from_url is not None:
				m3u_url_str = self._str('m3u_url')
				token_client = build_token_client_from_url(
					m3u_url_str, log=self.log)
				if token_client is not None:
					try:
						token_client.check_login()
						tvh_client = token_client
						self.log('[M3U-mgr] using auth-token TVH client '
						         '(derived from M3U URL)')
					except Exception as e:
						self.log('[M3U-mgr] auth-token fallback failed: %s' % e)
						tvh_client = None

			if tvh_client is not None:
				try:
					enrich_with_tvh(provider, tvh_client, log=self.log)
				except Exception as e:
					self.log('[M3U-mgr] TVH enrichment failed: %s' % e)
			else:
				self.log('[M3U-mgr] no TVH client available, skipping API enrichment')

			# ----- Path 3: URL-based tags via /playlist/tags endpoint -----
			# Applied EVEN when the previous enrichment paths worked, but only for
			# channels that ended up in 'Uncategorized'. Uses the same auth token as
			# the M3U URL - works without API permissions on the ticket.
			uncategorized = sum(1 for ch in provider.get_all_channels()
			                    if (ch.get('group') or '').lower() in
			                       ('', 'uncategorized', 'unknown'))
			if uncategorized > 0 and fetch_tvh_tags_via_url is not None:
				self.log('[M3U-mgr] %d uncategorized channels — trying '
				         'URL-based tag fetch via /playlist/tags' %
				         uncategorized)
				try:
					m3u_url_str = self._str('m3u_url')
					tag_map = fetch_tvh_tags_via_url(m3u_url_str,
					                                  log=self.log)
					if tag_map:
						updated = provider.apply_tag_mapping(tag_map)
						self.log('[M3U-mgr] URL-based tags: assigned tags '
						         'to %d previously uncategorized channels' %
						         updated)
					else:
						self.log('[M3U-mgr] URL-based tags fetch returned '
						         'empty map')
				except Exception as e:
					self.log('[M3U-mgr] URL-based tags fetch failed: %s' % e)

		# Optional mapping override (applied AFTER enrichment so user can
		# rename/reorder the TVH-derived categories)
		if self._bool('m3u_use_mapping'):
			mapping_path = self._str('m3u_mapping_file') or os.path.join(
				DEFAULT_BOUQUET_DIR, 'm3u-sort-override.xml')
			mapper = M3UMappingOverride(path=mapping_path, log=self.log)
			if mapper.load():
				self._apply_mapping_to_provider(provider, mapper)

		# Bouquet writer config
		settings = {
			# bouquet_prefix isn't configurable any more, always hardcoded
			'bouquet_prefix': M3U_BOUQUET_PREFIX,
			'bouquet_display_name': self._str('m3u_bouquet_name') or 'IPTV M3U',
			'service_type': self._str('m3u_service_type') or '1',
			'add_category_markers': True,
			'bouquet_dir': DEFAULT_BOUQUET_DIR,
			'picon_dir': DEFAULT_PICON_DIR,
			'download_picons': self._bool('m3u_picons_from_logo', True),
			# the setting existed in settings.xml, but the writer didn't get it -
			# radios always went to the .radio bouquet
			'enable_radio_bouquet': self._bool('enable_radio_bouquet', True),
			# Note: write_epgimport_files() was removed - direct EPG injection via
			# m3u_epg_injector replaced it. Cleanup still handles the legacy
			# /etc/epgimport/<prefix>.channels.xml + .sources.xml - that is done by
			# cleanup_m3u_bouquet(), which takes epgimport_dir from its own argument
			# (M3URefreshManager.cleanup() above).
		}

		# the user may have disabled the export during the fetch - check again
		# right before writing, otherwise the bouquet would be recreated right
		# after a cleanup
		if not self.can_run():
			self.log('[M3U-mgr] export disabled during refresh — not writing bouquet')
			return False

		writer = M3UBouquetWriter(provider, settings, log=self.log,
		                          translate=self._translate)
		if self._picon_wipe_requested:
			self._picon_wipe_requested = False
			writer._picon_wipe_pending = True
		try:
			writer.run()
		except Exception as e:
			self.log('[M3U-mgr] bouquet write failed: %s' % e)
			return False

		# Direct EPG injection into Enigma2 eEPGCache.
		# This makes EPG appear immediately without requiring the
		# external epgimport plugin to run.
		#
		# Gated by m3u_epg_inject_interval > 0: 0 = Disabled, >0 = interval for the
		# auto-inject outside the bouquet refresh. On every bouquet refresh the EPG
		# is always injected (when the interval > 0), since fresh XMLTV is at hand.
		# The stamp is written only when really >0 events were injected (the same
		# pattern as inject_epg_only).
		epg_inject_interval = self._int('m3u_epg_inject_interval', 14400)
		if (inject_epg_into_enigma is not None
		        and epg_inject_interval > 0
		        and provider._raw_epg_bytes):
			try:
				raw = self._decompress_epg(provider._raw_epg_bytes)
				stats = inject_epg_into_enigma(provider, raw, log=self.log)
				events_injected = (stats or {}).get('events_total', 0)
				if events_injected > 0:
					self._write_stamp(_EPG_INJECT_STAMP_M3U)
				else:
					self.log('[M3U-mgr] refresh_now: EPG injector returned 0 '
					         'events — not stamping inject success')
			except Exception as e:
				self.log('[M3U-mgr] EPG injection failed: %s' % e)

		# Update timestamp
		self._write_stamp(_STAMP_FILE)

		elapsed = time.time() - start
		self.log('[M3U-mgr] Refresh complete in %.1fs '
		         '(%d channels, %d categories)' %
		         (elapsed, provider.channel_count(),
		          len(provider.get_categories())))
		return True

	@staticmethod
	def _decompress_epg(raw):
		"""Decompress if needed (XMLTV may arrive gzipped/xz-ed)."""
		if raw[:2] == b'\x1f\x8b':
			raw = gzip.decompress(raw) if hasattr(gzip, 'decompress') \
				else gzip.GzipFile(fileobj=io.BytesIO(raw)).read()
		elif raw[:6] == b'\xfd7zXZ\x00' and lzma is not None:
			raw = lzma.decompress(raw)
		return raw

	@staticmethod
	def _write_stamp(path):
		try:
			with open(path, 'w') as f:
				f.write(str(int(time.time())))
		except Exception:
			pass

	def inject_epg_only(self):
		"""Light-weight EPG-only refresh (without a bouquet rebuild).

		Downloads the M3U (needed for the tvg_id -> service_ref mapping) + XMLTV and
		injects via eEPGCache. Skips: enrichment, mapping override, bouquet write,
		picon download.

		Use: periodic EPG refresh between bouquet refreshes (M3U bouquet typically
		a 24h interval, EPG a 4h interval).

		Returns: True when the injection ran, False on error or when the feature is
		disabled.

		Notes:
		    - no channel has '_service_ref' set here (only M3UBouquetWriter sets it on a
		        full refresh), so the existing userbouquet is read from disk first, a
		        {url: short_sref} map is built and mapped onto the channels - otherwise
		        inject_epg_into_enigma() would build an empty id_to_ref map and inject
		        0 events (a silent failure).
		      - the _EPG_INJECT_STAMP_M3U stamp is written only when events_total > 0 -
		      otherwise the auto-retry would be postponed by the whole interval
		        (typically 4h) after an injection of 0 events.
		Runs under _LOCK (non-blocking) - when a full refresh is running right now,
		it is skipped (the refresh injects the EPG itself).
		"""
		acquired = _LOCK.acquire(False)
		if not acquired:
			self.log('[M3U-mgr] inject_epg_only: refresh in progress, skipping')
			return False
		try:
			return self._do_inject_epg_only()
		finally:
			try:
				self._run_pending_cleanup()
			except Exception:
				pass
			try:
				_LOCK.release()
			except Exception:
				pass

	def _do_inject_epg_only(self):
		if not self._bool('enable_m3u_source', False):
			return False
		if inject_epg_into_enigma is None:
			self.log('[M3U-mgr] inject_epg_only: injector unavailable')
			return False
		epg_inject_interval = self._int('m3u_epg_inject_interval', 14400)
		if epg_inject_interval <= 0:
			return False

		m3u_url = self._str('m3u_url')
		if not m3u_url:
			return False

		# build the url -> sref map from the existing bouquet
		# scan the radio bouquet too (radio channels are kept there separately)
		# one URL may have several refs (several categories) - a list
		tv_bouquet, radio_bouquet = self._bouquet_paths()
		url_to_srefs = build_url_to_sref_from_bouquet(tv_bouquet)
		if os.path.isfile(radio_bouquet):
			for url, refs in build_url_to_sref_from_bouquet(radio_bouquet).items():
				lst = url_to_srefs.setdefault(url, [])
				for r in refs:
					if r not in lst:
						lst.append(r)
		if not url_to_srefs:
			self.log('[M3U-mgr] inject_epg_only: bouquet %s (and .radio) not '
			         'found or empty — run full M3U refresh first '
			         '(Settings → Refresh M3U now)' % tv_bouquet)
			return False
		self.log('[M3U-mgr] inject_epg_only: loaded %d url→sref mappings '
		         'from existing bouquet(s)' % len(url_to_srefs))

		start = time.time()

		# Fetch M3U
		try:
			provider = M3UProvider(m3u_url=m3u_url, epg_url='', log=self.log)
			provider.fetch_and_parse(fetch_epg=False)
		except Exception as e:
			self.log('[M3U-mgr] inject_epg_only: fetch/parse failed: %s' % e)
			return False

		# auto-derive the EPG URL - the same pattern as in refresh_now
		epg_url = self._derive_epg_url(provider)
		if not epg_url:
			self.log('[M3U-mgr] inject_epg_only: no EPG URL available')
			return False
		provider.fetch_epg(epg_url)

		if not provider._raw_epg_bytes:
			self.log('[M3U-mgr] inject_epg_only: empty EPG response')
			return False

		# attach _service_ref(s) to the channels by URL
		matched_sref = 0
		for ch in provider._channels:
			url = ch.get('url')
			refs = url_to_srefs.get(url) if url else None
			if refs:
				ch['_service_ref'] = refs[0]
				ch['_service_refs'] = list(refs)
				matched_sref += 1

		if matched_sref == 0:
			self.log('[M3U-mgr] inject_epg_only: 0 channels matched to bouquet '
			         '(URLs changed since bouquet was generated?) — skip')
			return False
		self.log('[M3U-mgr] inject_epg_only: %d/%d channels mapped to '
		         'service refs from bouquet' %
		         (matched_sref, provider.channel_count()))

		# Decompress + inject
		try:
			raw = self._decompress_epg(provider._raw_epg_bytes)
			# check the stats and DON'T write the stamp on 0 events
			stats = inject_epg_into_enigma(provider, raw, log=self.log)
			events_injected = (stats or {}).get('events_total', 0)
			if events_injected <= 0:
				self.log('[M3U-mgr] inject_epg_only: 0 events injected — NOT '
				         'updating stamp (will retry next watchdog tick)')
				return False
			# real success -> stamp
			self._write_stamp(_EPG_INJECT_STAMP_M3U)
			elapsed = time.time() - start
			self.log('[M3U-mgr] inject_epg_only complete in %.1fs '
			         '(%d events across %d services)' %
			         (elapsed, events_injected,
			          (stats or {}).get('services_total', 0)))
			return True
		except Exception as e:
			self.log('[M3U-mgr] inject_epg_only: injection failed: %s' % e)
			return False

	def _apply_mapping_to_provider(self, provider, mapper):
		"""Rewrite provider's internal channel list using mapping rules.

		A single pass over the channels. Previously pass 2 ("orphan" channels)
		brought back channels of a category with enabled="false" (they weren't in
		pass 1, so they were appended at the end) and renaming a category to the
		name of an existing one (nameOverride="Sport" with an existing "Sport")
		duplicated its channels (pass 1 walked `ordered` twice and `ch['group'] ==
		orig` matched again after the rename).
		"""
		# Filter channels (mutates each channel dict in place)
		kept = []
		for ch in provider._channels:
			if mapper.apply_channel_rule(ch):
				kept.append(ch)
		provider._channels = kept

		# Reorder/filter categories: ordered = [(orig_name, display_name), ...]
		src_cats = provider._categories
		ordered = mapper.filter_and_order_categories(src_cats)
		display_map = {}
		for orig, disp in ordered:
			display_map.setdefault(orig, disp)

		# categories the mapping explicitly disabled (enabled="false") - their
		# channels are dropped (even if categoryOverride didn't move them)
		disabled_cats = set()
		for rule in getattr(mapper, '_cat_rules', []):
			if not rule.get('enabled', True):
				disabled_cats.add(rule['name'])

		# single pass: every channel once - remap group to the display name.
		# Channels moved via categoryOverride to a category outside the mapping
		# stay (a category is created for them at the end).
		by_display = {}
		for ch in provider._channels:
			orig = ch['group']
			if orig in disabled_cats:
				continue
			disp = display_map.get(orig, orig)
			ch['group'] = disp
			by_display.setdefault(disp, []).append(ch)

		# category order: by the mapping (display names, no duplicates),
		# then the others in order of first appearance
		final_categories = []
		seen = set()
		for _orig, disp in ordered:
			if disp in by_display and disp not in seen:
				final_categories.append(disp)
				seen.add(disp)
		for ch in provider._channels:
			disp = ch['group']
			if disp in by_display and disp not in seen:
				final_categories.append(disp)
				seen.add(disp)

		final_channels = []
		for disp in final_categories:
			final_channels.extend(by_display.get(disp, []))

		provider._channels = final_channels
		provider._categories = final_categories

	# ------------------ Scheduler ------------------

	def _start_periodic(self, name, interval, callback, etimer_class=None,
	                    bgservice=None):
		"""Starts a periodic call of `callback` every `interval` seconds.
		Returns a handle for _stop_periodic or None on failure.

		Order of mechanisms:
		    1. framework bgservice.run_in_loop (when available) - CAUTION: it also
		          runs the callback once right away; the callback must be cheap (a tick),
		          because the BG worker thread is shared by all addons.
		    2. Enigma2 eTimer (etimer_class) in the main thread.
		    3. threading fallback: a single daemon thread + Event.wait.

		Notes:
		    - eTimer.callback: the original list is cleared before appending, so calls
		        don't accumulate on a repeated call.
		    - the threading fallback is a single daemon thread with threading.Event.wait()
		        - no Timer rebuild leak on every tick.
		"""
		if bgservice is not None and hasattr(bgservice, 'run_in_loop'):
			try:
				handle = bgservice.run_in_loop('m3u_' + name, interval, callback)
				self.log('[M3U-mgr] %s: bgservice loop scheduled, interval=%ds'
				         % (name, interval))
				return {'kind': 'bgservice', 'handle': handle, 'svc': bgservice}
			except Exception as e:
				self.log('[M3U-mgr] %s: bgservice.run_in_loop failed: %s' % (name, e))

		if etimer_class is not None:
			# Enigma2 native eTimer
			try:
				timer = etimer_class()
				# safe reset of the callback list (not all enigma builds have a stable
				# .callback API, hence try/except)
				try:
					del timer.callback[:]
				except Exception:
					pass
				timer.callback.append(callback)
				timer.start(interval * 1000, False)
				self.log('[M3U-mgr] %s: eTimer scheduled, interval=%ds'
				         % (name, interval))
				return {'kind': 'etimer', 'timer': timer}
			except Exception as e:
				self.log('[M3U-mgr] %s: eTimer setup failed: %s' % (name, e))
				return None

		# fallback: a single daemon thread + Event.wait (no cascading Timers)
		stop_event = threading.Event()

		def _loop():
			while not stop_event.wait(interval):
				if self._stop or stop_event.is_set():
					return
				try:
					callback()
				except Exception as e:
					self.log('[M3U-mgr] %s: scheduled call error: %s' % (name, e))

		t = threading.Thread(target=_loop, name='M3U-' + name)
		t.daemon = True
		t.start()
		self.log('[M3U-mgr] %s: threading scheduler started, interval=%ds'
		         % (name, interval))
		return {'kind': 'thread', 'thread': t, 'stop_event': stop_event}

	def _stop_periodic(self, handle):
		if not handle:
			return
		try:
			kind = handle.get('kind')
			if kind == 'bgservice':
				svc = handle.get('svc')
				if hasattr(svc, 'run_in_loop_stop'):
					svc.run_in_loop_stop(handle.get('handle'))
			elif kind == 'etimer':
				handle['timer'].stop()
			elif kind == 'thread':
				handle['stop_event'].set()
		except Exception:
			pass

	def schedule(self, etimer_class=None):
		"""
		Start periodic bouquet refresh (m3u_refresh_interval).

		Re-entrancy guard - when a timer already runs, don't create a second one.
		Previously every plugin login() called `schedule()` and created a NEW
		eTimer/Timer without cancelling the old one -> parallel refreshes + a
		thread leak.

		Note: bgservice.run_in_loop runs the callback right away - so bgservice
		isn't used for the refresh (the boot cooldown is handled by login()), only
		eTimer/threading.
		"""
		interval = self._int('m3u_refresh_interval', 0)
		if interval <= 0:
			self.log('[M3U-mgr] periodic refresh disabled')
			# cancel the previous one, if any
			self.cancel()
			return

		# already running - don't duplicate
		if self._timer is not None:
			self.log('[M3U-mgr] scheduler already running, skipping new schedule()')
			return

		self._stop = False
		self._timer = self._start_periodic('refresh', interval,
		                                   self.refresh_async,
		                                   etimer_class=etimer_class)

	def cancel(self):
		"""Cancels the periodic bouquet refresh."""
		if self._timer is not None:
			self._stop_periodic(self._timer)
			self._timer = None

	def _epg_inject_tick(self):
		"""Tick of the periodic EPG inject. Cheap - it only checks the age of the
		stamp (the bouquet refresh injects and stamps the EPG too, so nothing is
		done after a fresh refresh) and starts inject_epg_only in its own thread
		(doesn't hold up the BG worker / main thread)."""
		interval = self._int('m3u_epg_inject_interval', 0)
		if interval <= 0 or not self.can_run():
			return
		# when a bouquet refresh is due (the 24h refresh and the 4h tick meet
		# once a day), it injects the EPG itself - don't compete with it for
		# _LOCK
		if self.refresh_due():
			self.log('[M3U-mgr] epg tick: bouquet refresh is due, leaving EPG to it')
			return
		age = _stamp_age(_EPG_INJECT_STAMP_M3U)
		if age is not None and age < interval * 0.9:
			self.log('[M3U-mgr] epg tick: last inject %ds ago (< %ds), skipping'
			         % (int(age), interval))
			return
		t = threading.Thread(target=self.inject_epg_only, name='M3UEpgInject')
		t.daemon = True
		t.start()

	def schedule_epg_inject(self, etimer_class=None, bgservice=None):
		"""Periodic EPG-only inject by m3u_epg_inject_interval. Previously the
		setting only gated the injection on the bouquet refresh and the status line
		claimed "(every 4h)", but nothing scheduled it - the EPG expired between
		the 24h bouquet refreshes."""
		interval = self._int('m3u_epg_inject_interval', 0)
		if interval <= 0:
			self.log('[M3U-mgr] periodic EPG inject disabled')
			self.cancel_epg()
			return
		if self._epg_timer is not None:
			self.log('[M3U-mgr] EPG scheduler already running, skipping')
			return
		self._stop = False
		self._epg_timer = self._start_periodic('epg_inject', interval,
		                                       self._epg_inject_tick,
		                                       etimer_class=etimer_class,
		                                       bgservice=bgservice)

	def cancel_epg(self):
		"""Cancels the periodic EPG inject."""
		if self._epg_timer is not None:
			self._stop_periodic(self._epg_timer)
			self._epg_timer = None

	def cancel_all(self):
		self._stop = True
		self.cancel()
		self.cancel_epg()
