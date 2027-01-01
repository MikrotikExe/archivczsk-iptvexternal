# -*- coding: utf-8 -*-
"""
ConnectionMixin - connection/login to the Tvheadend server, state check,
login cache, watchdog and fast-recovery polling.

The most central block - controls the connection life cycle. The mixin is
attached to TvheadendContentProvider via inheritance.

IMPORTANT: the login cache, the watchdog state and the fast-recovery state belong to
the configuration profile (ProfileState in _common, reached with pstate_of(self)) -
every profile talks to its own server. They are mutable objects which these methods
change EXCLUSIVELY in-place (no rebind), so mutations are visible everywhere.

Thread workers (_loop, _poll_loop, _tick, _prefetch, _boot_epg_inject), eTimer,
threading and imdb_lookup are nested/local imports and travel with the methods.
Compatibility: Python 2.7 + Python 3.x
"""

from __future__ import absolute_import, unicode_literals, print_function

import sys
import threading
import time
from ._common import (
	pstate_of,
	_TVH_LOGIN_CACHE_TTL_OK, _TVH_LOGIN_CACHE_TTL_FAIL,
	_WATCHDOG_INTERVAL_MS,
	_FAST_RECOVERY_INTERVAL_SEC, _FAST_RECOVERY_MAX_ATTEMPTS,
	_maybe_cleanup_poster_cache,
)

# the bouquet generator is optional (mirror of provider/actions): graceful
# degradation when the .bouquet module fails to import. Methods guard with
# `... and TvheadendBouquetXmlEpgGenerator is not None`.
try:
	from .bouquet import TvheadendBouquetXmlEpgGenerator
except Exception:
	TvheadendBouquetXmlEpgGenerator = None


def _epg_inject_registry():
	"""Profiles whose EPG was already injected since Enigma2 started. Kept outside of the
	addon modules: they are thrown away when the addon is reloaded after an update, but
	the EPG stays in the memory of Enigma2 and doesn't have to be exported again."""
	reg = getattr(sys, '_archivczsk_tvheadend_epg', None)
	if reg is None:
		reg = {}
		sys._archivczsk_tvheadend_epg = reg
	return reg


# the start work of the profiles runs one after another, not at once
_BOOT_LOCK = threading.Lock()


class ConnectionMixin(object):
	def login(self, silent=False):
		# Disneyplus-style: required settings check + info dialog
		if not (self.get_setting('host') or '').strip() \
		   or not (self.get_setting('username') or '').strip() \
		   or not (self.get_setting('password') or '').strip():
			if not silent:
				self.show_info(self._(
				    "To display content, you must enter TVH server "
				    "(host, username, password) in the addon settings"),
				    noexit=True)
			return False

		# Python 2 - best-effort run, only a one-time notice in the log
		if sys.version_info[0] < 3:
			if not getattr(self, '_py2_warned', False):
				try:
					self.log_info("[Tvheadend] WARNING: running on "
					              "Python 2.x — best-effort mode")
				except Exception:
					pass
				self._py2_warned = True

		# clean the poster cache (at most once a week) - here, not in __init__
		try:
			_maybe_cleanup_poster_cache(pstate_of(self))
		except Exception:
			pass

		# sync the IMDb lookup feature flag with the current setting. Called on
		# every login() - a toggle in Settings takes effect without a restart (the
		# framework calls login() after a settings change via login_data_changed).
		# cp.log_info() (the framework logger) goes to archivCZSK.log, the stdlib
		# logger isn't captured by E2.
		try:
			from . import imdb_lookup as _imdb
			raw = self.get_setting('online_metadata_lookup')
			# ArchivCZSK returns bool for type="bool" settings, but to be safe
			# "true"/"1"/True/1 are accepted too.
			if isinstance(raw, bool):
				enabled = raw
			else:
				enabled = str(raw).strip().lower() in ('true', '1', 'yes')
			_imdb.set_enabled(enabled)
			self.log_info('IMDb lookup setting raw=%r resolved=%s' %
			              (raw, 'ON' if enabled else 'OFF'))
		except Exception as _e:
			try:
				self.log_info('IMDb lookup setup failed: %s' % _e)
			except Exception:
				pass

		# invalidate the login cache on every login() call via a settings change.
		# (The framework calls login_data_changed -> login(silent=True) after a
		# change of the credentials.)
		self._invalidate_tvh_login_cache()
		try:
			self.tvh.invalidate_auth_cache()
		except Exception:
			pass

		# ArchivCZSK calls the start login in the GUI thread. The connection check goes over
		# the network and would freeze the receiver until the server answers (or until the
		# timeout), so there it runs in the background and the rest continues after it.
		if silent and threading.current_thread().name == 'MainThread':
			_lt = threading.Thread(target=self._login_check_bg, name='TVHLoginCheck')
			_lt.daemon = True
			_lt.start()
		else:
			self._login_finish(self._login_check(), silent)

		# watchdog timer - started once on the first login() (preload="yes" in
		# addon.xml means the login runs on E2 boot). Periodically (5 min) calls
		# _check_tvh_silent(force=True) and when it detects an OFFLINE -> ONLINE
		# transition, it starts a bouquet refresh + picon download automatically.
		# This removes the need to open the plugin manually after a TVH server
		# restart.
		try:
			self._maybe_start_watchdog()
		except Exception:
			pass

		# Note: the "Plugin is not configured" dialog is shown from root() by
		# raising AddonErrorException - the framework catches it in run() via
		# `except AddonErrorException: client.showError(str(e))`. Nothing is shown
		# here in login() (always returns True), so the framework gets control over
		# calling root().

		# always returns True so the framework loads root() - regardless of the TVH state.
		# The individual root() / live_root() / archive_channels() verify the
		# TVH login as needed via _check_tvh_silent().
		return True

	def _login_check_bg(self):
		tvh_ok = self._login_check()
		if self.closed:
			return
		try:
			# back to the GUI thread, timers and background tasks are created there
			from twisted.internet import reactor
			reactor.callFromThread(self._login_finish, tvh_ok, True)
		except ImportError:
			self._login_finish(tvh_ok, True)

	def _login_check(self):
		# test the TVH connectivity (without raising - a failure doesn't block the
		# plugin, the Settings menu stays accessible even when TVH is temporarily down)
		tvh_ok = False
		tvh_err = ''
		if self.tvh.is_configured():
			try:
				self.tvh.check_login()
				tvh_ok = True
			except Exception as e:
				tvh_ok = False
				tvh_err = str(e)
		# update the cache so _check_tvh_silent() doesn't go to the server again right away
		pstate_of(self).login_cache['ts'] = int(time.time())
		pstate_of(self).login_cache['ok'] = tvh_ok
		# root() decides by 'reason' - without it the menu stayed completely empty
		# (not even Settings) until this cache entry expired
		pstate_of(self).login_cache['reason'] = 'ok' if tvh_ok else 'unreachable'
		pstate_of(self).login_cache['last_error'] = tvh_err
		return tvh_ok

	def _login_finish(self, tvh_ok, silent):
		"""Everything that follows after the connection check. No network calls here."""
		if self.closed:
			return
		# TVH-related background work only with a working connection
		if tvh_ok:
			# lazy initialisation of the bouquet generator
			if self._bouquet_gen is None and TvheadendBouquetXmlEpgGenerator is not None:
				try:
					self._bouquet_gen = TvheadendBouquetXmlEpgGenerator(self)
				except Exception:
					self._bouquet_gen = None

			# start the picon download in the background (non-blocking)
			try:
				self.tvh.init_picons_async()
			except Exception:
				pass

			# HTSP: prefetch of the channels and tags in the background, so they are in the
			# cache when the user opens the menu. The EPG is read only by the EPG export.
			try:
				if self.tvh.is_htsp_mode():
					import threading as _th
					def _prefetch():
						try:
							self.tvh.htsp_fetch_metadata(with_epg=False,
							                             channels_only=True)
						except Exception:
							pass
					# Thread(daemon=...) doesn't exist on py2 (TypeError)
					_pt = _th.Thread(target=_prefetch)
					_pt.daemon = True
					_pt.start()
			except Exception:
				pass

			# EPG injection ALWAYS after a GUI/Enigma2 start.
			_boot_inject_started = False
			# On start the framework itself runs loop(refresh bouquet) +
			# loop_changed(refresh xmlepg) for every addon - BUT xmlepg without
			# force, so when the checksum didn't change (epg.dat survived the restart),
			# the export is SKIPPED and with a cleared cache the EPG would be missing.
			# Solution: our own refresh_bouquet is NOT called (the framework does it -
			# calling it a second time concurrently = race condition), instead we wait
			# until the framework finishes its start bouquet refresh
			# (bouquet_refresh_running flag) and then FORCE one xmlepg export
			# (force=True). Runs in the background (thread) so it doesn't block the
			# login/GUI. Once per plugin run.
			_epg_key = pstate_of(self).profile_id or 'main'
			if not self._epg_injected_this_boot and _epg_key in _epg_inject_registry():
				# the addon was only reloaded: the framework checks the bouquets by itself
				self._epg_injected_this_boot = True
				_boot_inject_started = True
			if self._bouquet_gen is not None and not self._epg_injected_this_boot:
				try:
					if bool(self._bouquet_gen.get_setting('enable_userbouquet')):
						self._epg_injected_this_boot = True
						_boot_inject_started = True
						import threading as _threading
						import time as _time_mod

						def _boot_epg_inject():
							try:
								# wait until the framework finishes its start
								# bouquet refresh (max ~90s), so load_channel_list and the
								# enigma EPG write don't collide.
								for _ in range(90):
									if not getattr(self._bouquet_gen,
									                'bouquet_refresh_running', False):
										break
									_time_mod.sleep(1)
								# a small margin so the framework's (non-forced)
								# xmlepg that runs right after the bouquet finishes too
								_time_mod.sleep(3)
								with _BOOT_LOCK:
									if self.closed:
										return
									self.log_info('[Tvheadend.bouquet] startup EPG '
									              'injection (after GUI/E2 restart) - '
									              'forcing export (force)')
									_started = int(_time_mod.time())
									self._bouquet_gen.refresh_xmlepg(force=True)
									# the framework only logs a failed export, a successful one
									# stores its time
									_last = (self.load_cached_data('enigmaepg') or {}).get('last_export', 0)
									if _last >= _started and not self.closed:
										_epg_inject_registry()[_epg_key] = _last
									self.log_info('[Tvheadend.bouquet] startup EPG '
									              'injection finished')
							except Exception as _be:
								try:
									self.log_error('[Tvheadend.bouquet] startup '
									               'EPG injection failed: %s' % _be)
								except Exception:
									pass

						_bt = _threading.Thread(target=_boot_epg_inject,
						                        name='TVHBootEpgInject')
						_bt.daemon = True
						_bt.start()
				except Exception as e:
					try:
						self.log_error('[Tvheadend.bouquet] startup EPG injection '
						               'scheduling failed: %s' % e)
					except Exception:
						pass

			# bouquet/EPG export in the background with TTL protection (for a silent
			# re-login from the HTTP handler). Skipped when the start injection above
			# just ran - it already does a full force refresh, further calls would only
			# collide needlessly (bouquet_refresh_running would skip them anyway).
			if self._bouquet_gen is not None and not _boot_inject_started:
				try:
					self._maybe_trigger_exports(silent=bool(silent))
				except Exception:
					pass

				# auto-refresh of the bouquet + EPG by the configured interval (4/8/16/24h)
				try:
					self._maybe_auto_refresh_bouquet()
				except Exception:
					pass

			# No independent EPG auto-inject - the framework `BouquetXmlEpgGenerator`
			# calls `refresh_xmlepg()` every 4 hours + on a settings change when
			# `enable_xmlepg=True`. In addition it is triggered by
			# `bouquet_refresh_interval` via `_maybe_auto_refresh_bouquet()` above.

	def _quick_login_for_http_handler(self):
		"""Light-weight login for the HTTP handler.

		A full `login(silent=True)` from the HTTP handler `get_url_by_channel_key()`
		would do on every channel playback:
		    - _maybe_cleanup_poster_cache (fast, but runs)
		  - lazy init bouquet generator
		    - init_picons_async (spawns a thread every time - _picon_worker_lock
		        prevents a parallel download, but it is still needless thread overhead)
		  - _maybe_trigger_exports + _maybe_auto_refresh_bouquet

		For the HTTP handler it is enough to verify the TVH connectivity via the cache.
		The bouquet refresh / picon download is started by the watchdog or a full login().
		"""
		if not self.tvh.is_configured():
			return False
		try:
			# use the cache (default 30s) - when streaming, many channels a second
			# would otherwise hammer TVH /api/serverinfo.
			return self._check_tvh_silent()
		except Exception:
			return False


	def _maybe_start_watchdog(self):
		"""Starts a periodic watchdog timer that detects TVH coming back online.

		Without it the user had to either open the plugin in the GUI or wait for the
		next stream attempt after a TVH server restart. The watchdog runs in the
		background (eTimer + threading fallback) and:
		    - calls _check_tvh_silent(force=True) every 5 minutes
		    - when it detects an OFFLINE->ONLINE transition, it starts in the background:
		            a) a bouquet refresh (via the existing _bouquet_gen)
		            b) a picon download (via init_picons_async)
		    - when ONLINE, it additionally checks whether the bouquet auto-refresh
		        interval elapsed (useful when the user never opens the plugin in the GUI
		        and the HTTP handler isn't used either)
		"""
		if pstate_of(self).watchdog['started']:
			return

		def _tick_work():
			if self.closed:
				return
			try:
				prev = pstate_of(self).watchdog.get('last_state')
				now_ok = self._check_tvh_silent(force=True)
				pstate_of(self).watchdog['last_state'] = now_ok

				if now_ok and prev is False:
					# OFFLINE -> ONLINE transition
					try:
						self.log_info('[Tvheadend] watchdog: TVH back online — '
						      'triggering bouquet + picon refresh')
					except Exception:
						pass
					# lazy-init the bouquet gen if not yet
					if self._bouquet_gen is None and TvheadendBouquetXmlEpgGenerator is not None:
						try:
							self._bouquet_gen = TvheadendBouquetXmlEpgGenerator(self)
						except Exception:
							pass
					# background refresh (non-blocking)
					if self._bouquet_gen is not None:
						try:
							# bouquet_settings_changed chains refresh_bouquet -> EPG,
							# so the bouquet/EPG is renewed after TVH comes back online.
							self._bouquet_gen.bouquet_settings_changed('watchdog_online', None)
							with open(pstate_of(self).bouquet_refresh_stamp, 'w') as f:
								f.write(str(int(time.time())))
						except Exception:
							pass
					try:
						self.tvh.init_picons_async()
					except Exception:
						pass

				# periodic auto-refresh check even when the user didn't open the plugin
				if now_ok and self._bouquet_gen is not None:
					try:
						self._maybe_auto_refresh_bouquet()
					except Exception:
						pass
					# no EPG auto-inject in the watchdog - the framework itself
					# triggers refresh_xmlepg after refresh_bouquet when
					# enable_xmlepg=True.
			except Exception as e:
				try:
					self.log_info('[plugin.tvheadend]watchdog error: %s' % e)
				except Exception:
					pass

		def _tick():
			# eTimer calls this in the GUI thread - the check goes over the network and
			# would freeze the receiver when the server doesn't answer
			_wt = threading.Thread(target=_tick_work, name='TVHWatchdogTick')
			_wt.daemon = True
			_wt.start()

		# try the enigma eTimer, fallback threading
		try:
			from enigma import eTimer
			t = eTimer()
			try:
				del t.callback[:]
			except Exception:
				pass
			t.callback.append(_tick)
			# False = repeating timer (not singleshot)
			t.start(_WATCHDOG_INTERVAL_MS, False)
			pstate_of(self).watchdog['timer'] = t
			pstate_of(self).watchdog['started'] = True
			try:
				self.log_info('[Tvheadend] watchdog started '
				      '(eTimer, interval=%d min)' % (_WATCHDOG_INTERVAL_MS // 60000))
			except Exception:
				pass
		except ImportError:
			# fallback: daemon thread + Event.wait
			import threading as _th
			ev = _th.Event()
			pstate_of(self).watchdog['stop_event'] = ev
			interval_sec = _WATCHDOG_INTERVAL_MS // 1000

			def _loop():
				while not ev.wait(interval_sec):
					_tick_work()

			th = _th.Thread(target=_loop, name='TVHWatchdog')
			th.daemon = True
			th.start()
			pstate_of(self).watchdog['timer'] = th
			pstate_of(self).watchdog['started'] = True


	def _check_tvh_silent(self, force=False):
		"""Returns True when the TVH server is configured and the login works.

		TTL cache with an asymmetric TTL (30s on success, 5s on failure) - when TVH
		fails transiently, the next attempt runs soon. 'reason' tracking
		('not_configured' / 'unreachable' / 'ok') distinguishes the error states in
		root().
		Details:
		    - on the first failure an immediate retry with force_reauth=True (handles
		        the digest auth nonce expiry - the TVH server occasionally drops the nonce
		        after a few minutes idle and requests doesn't always manage to renew the
		        state between threads)
		    - when the check still fails, a background fast-recovery poll starts via
		        _maybe_start_fast_recovery_poll() - the user doesn't have to press retry
		        manually; after TVH comes up the cache is updated silently and the next
		        navigation works

		The caller can find the reason via the get_tvh_state() method below.

		Shares the core (_do_tvh_login_check) with
		_check_tvh_silent_no_recurse_for_poll; the variant without recursion is only
		the `start_recovery_on_fail` flag.
		"""
		now = int(time.time())
		c = pstate_of(self).login_cache
		if not force:
			ttl = _TVH_LOGIN_CACHE_TTL_OK if c['ok'] else _TVH_LOGIN_CACHE_TTL_FAIL
			if (now - c['ts']) < ttl:
				return c['ok']
		return self._do_tvh_login_check(start_recovery_on_fail=True)


	def _do_tvh_login_check(self, start_recovery_on_fail):
		"""Shared core for _check_tvh_silent + _check_tvh_silent_no_recurse_for_poll.

		Performs a two-phase check (first attempt + force_reauth retry), updates the
		module-level _TVH_LOGIN_CACHE and (when start_recovery_on_fail=True) starts the
		background fast-recovery poll via _maybe_start_fast_recovery_poll on failure.

		Returns True/False.
		"""
		now = int(time.time())
		c = pstate_of(self).login_cache

		if not self.tvh.is_configured():
			c['ts'] = now
			c['ok'] = False
			c['reason'] = 'not_configured'
			c['last_error'] = ''
			return False

		# two-phase check: first attempt on the existing auth state,
		# second attempt with a fresh HTTPDigestAuth (force_reauth=True)
		# handles the digest auth nonce expiry after an idle period.
		err = ''
		ok = False
		try:
			self.tvh.check_login()
			ok = True
		except Exception as e:
			err = str(e)
			try:
				time.sleep(0.3)  # short wait for the network to settle
				self.tvh.check_login(force_reauth=True)
				ok = True
				err = ''
				try:
					self.log_info('[Tvheadend] check_login: recovered on retry '
					      'with force_reauth (was: %s)' % e)
				except Exception:
					pass
			except Exception as e2:
				err = str(e2)

		# a refusal because of the concurrent connection limit is NOT an outage.
		# The server runs, it is only busy (typically a live stream runs). It used
		# to be evaluated as 'unreachable', the plugin switched to the error menu
		# and also started the fast-recovery poll, which tried further connections
		# every 10 seconds 30x in a row - all refused the same way.
		if not ok:
			try:
				if self.tvh.htsp_connlimit_active():
					ok = True
					err = ''
			except Exception:
				pass

		c['ts'] = now
		c['ok'] = ok
		c['reason'] = 'ok' if ok else 'unreachable'
		c['last_error'] = err

		if not ok and start_recovery_on_fail:
			try:
				self._maybe_start_fast_recovery_poll()
			except Exception:
				pass

		return ok

	def _add_connlimit_notice(self):
		"""When the server is refusing connections because of the limit right now,
		explain it to the user instead of a generic "failed to load". Returns True
		when it added an item."""
		try:
			if not self.tvh.htsp_connlimit_active():
				return False
		except Exception:
			return False
		self.add_dir(self._("Tvheadend refused the connection — user connection "
		                    "limit reached (a stream is probably running). "
		                    "Showing last known data."),
		             cmd=self.action_retry_tvh_root,
		             info_labels={'title': self._("Server busy")})
		return True


	def get_tvh_state(self):
		"""Returns the tuple (ok, reason, last_error) for the higher-level logic."""
		c = pstate_of(self).login_cache
		return (c['ok'], c.get('reason'), c.get('last_error') or '')


	def _invalidate_tvh_login_cache(self):
		"""Forces a fresh check on the next _check_tvh_silent()."""
		pstate_of(self).login_cache['ts'] = 0


	def _maybe_start_fast_recovery_poll(self):
		"""Starts a background poll thread that tries the TVH check every 10s until
		TVH recovers. Max 5 minutes (30 attempts), then it stops - the watchdog tick
		(every 5 min) restores the normal cycle.

		Goal: the user doesn't have to press Retry manually after a TVH transient
		failure. After TVH comes up the cache silently switches to ok=True and the
		next navigation sees everything fine.

		Idempotent: when it already runs, a second call does nothing.

		The check-and-set is protected by _FAST_RECOVERY_LOCK against a race
		condition when 2+ threads call this method at once.
		"""
		import threading as _th
		# atomic check-and-set instead of the vulnerable
		# `if not running: ... running = True` combination
		with pstate_of(self).fast_recovery_lock:
			if pstate_of(self).fast_recovery.get('running'):
				return  # already running
			ev_stop = _th.Event()
			pstate_of(self).fast_recovery['stop_event'] = ev_stop
			pstate_of(self).fast_recovery['running'] = True

		def _poll_loop():
			try:
				self.log_info('[Tvheadend] fast-recovery poll started '
				      '(every %ds, max %d attempts)' %
				      (_FAST_RECOVERY_INTERVAL_SEC, _FAST_RECOVERY_MAX_ATTEMPTS))
			except Exception:
				pass
			for attempt in range(_FAST_RECOVERY_MAX_ATTEMPTS):
				# Event.wait with timeout - can be cancelled any time via set()
				if ev_stop.wait(_FAST_RECOVERY_INTERVAL_SEC):
					break  # cancelled
				try:
					# force=True to bypass the TTL cache (the 5s is still valid)
					ok = self._check_tvh_silent_no_recurse_for_poll()
					if ok:
						try:
							self.log_info('[Tvheadend] fast-recovery: TVH back '
							      'online after %d attempts (%ds total)' %
							      (attempt + 1,
							       (attempt + 1) * _FAST_RECOVERY_INTERVAL_SEC))
						except Exception:
							pass
						break
				except Exception:
					pass
			# reset the running flag under the lock, the same lock as the
			# check-and-set in _maybe_start_fast_recovery_poll, so a
			# following call sees running=False atomically
			with pstate_of(self).fast_recovery_lock:
				pstate_of(self).fast_recovery['running'] = False
			try:
				self.log_info('[plugin.tvheadend] fast-recovery poll ended')
			except Exception:
				pass

		t = _th.Thread(target=_poll_loop, name='TVHFastRecovery')
		t.daemon = True
		pstate_of(self).fast_recovery['thread'] = t
		t.start()


	def _check_tvh_silent_no_recurse_for_poll(self):
		"""Variant of _check_tvh_silent that does NOT call the fast-recovery (because
		we ARE the fast-recovery). Helps to avoid recursion / repeated thread spawns.

		Calls the shared core _do_tvh_login_check(start_recovery_on_fail=False)
		instead of a duplicate copy of the whole _check_tvh_silent logic.
		"""
		return self._do_tvh_login_check(start_recovery_on_fail=False)




	def _guess_tvh_error_hint(self, err):
		"""Guesses a user friendly hint from a technical requests/urllib error
		message, saying what the user should check in the Settings.

		Covers the typical reasons of a failed connection to TVH:
		- DNS error (Name or service not known, gaierror, getaddrinfo failed)
		  → "Server name not found — check 'host' in Settings"
		- connection refused (TVH not started or wrong port)
		  → "Connection refused — wrong port or TVH not running"
		- timeout (network routing error or a blocking firewall)
		  → "Connection timeout — check IP/host and firewall"
		- 401 Unauthorized (wrong credentials)
		  → "Authentication failed — check username/password"
		- 403 Forbidden (the user lacks permissions)
		  → "Forbidden — TVH user lacks permissions"
		- 404 Not Found (wrong API path - non-standard TVH build?)
		  → "API endpoint not found — wrong TVH version?"
		- other: returns None (the caller shows only the raw error line)
		"""
		if not err:
			return None
		e = str(err).lower()
		# the concurrent connection limit must be distinguished BEFORE the other
		# patterns - the message contains a word that would otherwise wrongly fall
		# into the generic network branch. It is not a network fault nor a wrong
		# password, only a busy server.
		if 'connlimit' in e or 'limit súbežných' in e or 'limit sucasnych' in e:
			return self._("⚠ Tvheadend refused the connection — user connection "
			              "limit reached (a stream is probably running). "
			              "Credentials are fine.")
		# order matters - some errors may have several keywords
		if ('name or service not known' in e or 'gaierror' in e or
		    'getaddrinfo failed' in e or 'temporary failure in name resolution' in e or
		    'nodename nor servname' in e):
			return self._("⚠ Server name not found — check 'host' field in Settings")
		if 'connection refused' in e or 'econnrefused' in e:
			return self._("⚠ Connection refused — wrong port, or TVH server not running")
		if 'timed out' in e or 'timeout' in e:
			return self._("⚠ Connection timeout — check IP/host, network and firewall")
		if '401' in e or 'unauthorized' in e or 'authentication failed' in e:
			return self._("⚠ Authentication failed — check username and password")
		if '403' in e or 'forbidden' in e:
			return self._("⚠ Forbidden — TVH user lacks API permissions")
		if '404' in e or 'not found' in e:
			return self._("⚠ API endpoint not found — wrong TVH version or path?")
		if 'no route to host' in e or 'ehostunreach' in e or 'network is unreachable' in e:
			return self._("⚠ No route to host — check network connection")
		if 'ssl' in e or 'certificate' in e:
			return self._("⚠ SSL/certificate error — try disabling HTTPS or fix cert")
		return None


	def _render_tvh_error_lines(self, err, max_lines=3, max_chars=150):
		"""Splits a multi-line error string and adds it as 1-3 add_dir items. Goal:
		the user sees the underlying error too (typically the second line from the
		api_get wrapper), not only the wrapper text "Tvheadend API request failed.".

		The caller is responsible for adding the retry item before this.
		"""
		if not err:
			return
		# split into lines, filter empty ones, trim each to max_chars
		parts = [p.strip() for p in err.split('\n') if p.strip()]
		for i, part in enumerate(parts[:max_lines]):
			prefix = "✗ " if i == 0 else "  → "
			title = self._("Last error") if i == 0 else self._("Detail")
			self.add_dir(prefix + part[:max_chars],
			             cmd=self.action_retry_tvh_root,
			             info_labels={'title': title})
