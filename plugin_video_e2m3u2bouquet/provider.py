# -*- coding: utf-8 -*-
"""
E2M3U2Bouquet content provider - main UI orchestrator of the M3U -> Enigma2 bouquet workflow.
"""

from __future__ import absolute_import, unicode_literals, print_function

import io
import os
import time
import threading

from tools_archivczsk.contentprovider.provider import CommonContentProvider
from tools_archivczsk.contentprovider.exception import (
	AddonErrorException, AddonInfoException,
)

from .m3u_manager import M3URefreshManager
from .m3u_bouquet import M3U_BOUQUET_PREFIX, DEFAULT_BOUQUET_DIR, DEFAULT_PICON_DIR
from .m3u_provider import mask_url
from ._paths import data_path
from ._player import migrate_player_name

try:
	from urllib.parse import urlparse
except ImportError:
	from urlparse import urlparse


# player_name is a setting of the ArchivCZSK "player" type (values of the core: "0" default
# = global player setting, "1" gstplayer, "2" exteplayer3, "3" DMM, "4" DVB, "5003"
# ExteplayerService). m3u_manager.py works with a service_type string, so the provider
# converts it with the function of the core - the same as the bouquets of the other addons.
def _player_name_to_service_type(pn):
	try:
		from Plugins.Extensions.archivCZSK.engine.player.info import auto_used_player2stype
		return str(auto_used_player2stype(str(pn)))
	except Exception:
		return {'1': '5001', '2': '5002', '3': '8193', '4': '1'}.get(str(pn), '4097')

# Settings whose change regenerates the bouquet (see
# _maybe_init_m3u_manager / _on_bouquet_settings_changed)
_BOUQUET_SETTINGS = (
	'm3u_url',
	'm3u_epg_url',
	'enable_userbouquet',
	'enable_radio_bouquet',
	'm3u_bouquet_name',
	'm3u_picons_from_logo',
	'm3u_use_mapping',
	'm3u_mapping_file',
	'm3u_enrich_from_tvh',
	'm3u_refresh_interval',
	'm3u_epg_inject_interval',
	'player_name',
)


def _bouquet_files():
	"""(tv_path, radio_path) of the generated userbouquet."""
	return (
		os.path.join(DEFAULT_BOUQUET_DIR,
		             'userbouquet.{}.tv'.format(M3U_BOUQUET_PREFIX)),
		os.path.join(DEFAULT_BOUQUET_DIR,
		             'userbouquet.{}.radio'.format(M3U_BOUQUET_PREFIX)),
	)


def _count_bouquet_channels(path):
	"""Number of REAL channels in the bouquet file - skips the category markers
	(1:64:...). Previously all #SERVICE lines were counted, so "Bouquet file:
	N channels" included the markers too."""
	count = 0
	try:
		# io.open + errors='replace': on Py2 open() would return bytes and
		# non-ASCII names could fail on comparison
		with io.open(path, 'r', encoding='utf-8', errors='replace') as f:
			for line in f:
				if not line.startswith('#SERVICE '):
					continue
				parts = line[len('#SERVICE '):].split(':')
				if len(parts) > 1 and parts[1] == '64':
					continue
				count += 1
	except Exception:
		pass
	return count


def _shorten_url(u, n=40):
	"""Shortened URL for the status line - host + the beginning of the path,
	secret query values masked. Previously the end of the URL (the last 12
	characters), i.e. the end of the auth token, was shown too."""
	if not u:
		return '(not set)'
	masked = mask_url(u)
	try:
		p = urlparse(masked)
		if p.scheme and p.netloc:
			short = '{}://{}{}'.format(p.scheme, p.netloc, p.path)
			if p.query:
				short += '?…'
		else:
			short = masked
	except Exception:
		short = masked
	if len(short) <= n:
		return short
	return short[:n - 1] + '…'


class E2M3U2BouquetContentProvider(CommonContentProvider):
	"""Main content provider for M3U -> Enigma2 bouquet."""

	name = 'e2m3u2bouquet'

	def __init__(self):
		CommonContentProvider.__init__(self, name=self.name)
		# ArchivCZSK 4.0 player list - one-time conversion of the old DVB value (see _player.py)
		migrate_player_name(self)
		self._m3u_manager = None
		self._m3u_lock = threading.Lock()

		# `login_optional_settings_names` is DELIBERATELY not set. The framework
		# (engine/addon.py Settings.__call_change_notifier) keeps the notifications
		# delayed during an open settings dialog in a dict keyed by the setting NAME:
		# `delayed_notifiers[name] = (cbk, value)`. When the same setting is registered
		# in two mechanisms (login_optional_settings_names -> login_data_changed and
		# add_setting_change_notifier -> _on_bouquet_settings_changed), the second write
		# OVERWRITES the first and only one callback is called after the dialog closes -
		# that is why `_on_bouquet_settings_changed` "simply wasn't called" when
		# `enable_userbouquet` was switched off. All bouquet settings are now ONLY in
		# the addon notifier (_BOUQUET_SETTINGS), which the framework calls directly
		# (synchronously, without the `login_refresh_running` guard). So that the
		# notifier is registered even when the M3U URL is empty on the first login,
		# the manager is initialised in login() before the URL check.

	def login(self, silent):
		"""Disneyplus-style login: required setting check + show_info.

		On every login the manager is initialised and an auto-refresh runs when
		enable_userbouquet is ON. The framework calls login() on every opening of the
		plugin - on the first opening with a filled URL the bouquet is generated
		automatically.

		Poll-based cleanup check: when the setting is OFF and the generated files are
		still on disk, a cleanup runs.

		Boot cooldown - the refresh runs only when the stamp is older than
		m3u_refresh_interval (or missing); previously every box start downloaded the
		playlist + picons again. After the export is enabled again the periodic
		refresh is scheduled again (cleanup() cancels it).
		"""
		# manager + notifiers init ALWAYS (even with an empty URL - see __init__)
		mgr = self._maybe_init_m3u_manager()

		# Disneyplus-style: required settings check + info dialog
		if not (self.get_setting('m3u_url') or '').strip():
			if not silent:
				self.show_info(self._(
				    "To display content, you must enter M3U playlist URL "
				    "in the addon settings"), noexit=True)
			return False

		if mgr is None:
			return True

		try:
			if mgr.is_enabled() and mgr.can_run():
				# setting ON path: refresh only when due (boot cooldown)
				if mgr.refresh_due():
					mgr.refresh_async()
				else:
					self.log_info('[m3u] login: last refresh is recent — '
					              'skipping boot refresh')
				# the scheduler may have been cancelled by a previous cleanup() - re-arm
				self._schedule_timers(mgr)
			else:
				# setting OFF path (poll-based detection of the toggle off):
				# when the generated files are still on disk, clean up.
				self._cleanup_if_files_present(mgr, 'login')
		except Exception as e:
			try:
				self.log_error('[m3u] login: auto-refresh/cleanup failed: %s' % e)
			except Exception:
				pass
		return True

	def root(self):
		"""Root menu: a 'Settings' folder with the status + manual actions
		(TVH-style sub-menu). An empty M3U URL doesn't get here - login() returns
		False then and the framework doesn't call root()."""
		self.add_dir(self._('Settings'),
		             cmd=self.settings_menu,
		             info_labels={'title': self._('Settings')})

	def _to_bool(self, v):
		if v is None or v == '':
			return False
		s = str(v).lower()
		return s in ('1', 'true', 'yes', 'on')

	# ------------------------------------------------------------------
	# Settings sub-menu (status + manual actions, TVH-style)
	# ------------------------------------------------------------------

	def settings_menu(self):
		"""Settings sub-menu - status info + manual actions + diagnostics.

		Structure (TVH style):
		    - status lines (URL, last refresh, EPG age, ...)
		    - separator
		    - manual actions (Refresh, Inject EPG, Cleanup, ...)
		    - diagnostics separator
		    - show paths
		"""
		m3u_url = (self.get_setting('m3u_url') or '').strip()
		enable_userbouquet = self._to_bool(self.get_setting('enable_userbouquet'))

		# --- status section (always) ---
		for line in self._build_status_lines():
			self.add_dir(line, cmd=self.settings_menu,
			             info_labels={'title': line})

		# --- action section (only when the M3U URL is filled) ---
		if m3u_url:
			self.add_dir('─' * 32, cmd=self.settings_menu,
			             info_labels={'title': self._('M3U Actions')})

			if enable_userbouquet:
				# unified with Tvheadend - all heavy operations run in the background,
				# so the UI/menu doesn't freeze.
				self.add_dir(self._('Refresh M3U playlist + EPG now'),
				             cmd=self.action_m3u_refresh_async)
				self.add_dir(self._('Inject EPG only (no playlist refresh)'),
				             cmd=self.action_m3u_inject_epg)
				if self._to_bool(self.get_setting('m3u_picons_from_logo')):
					# full picon reset (delete + download again)
					self.add_dir(self._('Force re-download all M3U picons (delete + fresh)'),
					             cmd=self.action_m3u_picon_refresh)
			else:
				self.add_dir(self._('⚠ Userbouquet export is disabled in settings'),
				             cmd=self.settings_menu,
				             info_labels={'title': self._('Disabled')})

			# cleanup (when a bouquet exists - TV or Radio)
			ub_tv, ub_radio = _bouquet_files()
			if os.path.isfile(ub_tv) or os.path.isfile(ub_radio):
				self.add_dir(self._('✗ Remove M3U bouquet'),
				             cmd=self.action_m3u_cleanup)

		# --- diagnostics (always) ---
		self.add_dir('─' * 32, cmd=self.settings_menu,
		             info_labels={'title': self._('Diagnostics')})

		self.add_dir(self._('Show paths and generated files'),
		             cmd=self.action_show_paths,
		             info_labels={'title': self._('Paths')})

	def _build_status_lines(self):
		"""Status info for the Settings sub-menu (M3U side)."""
		lines = []
		m3u_url = (self.get_setting('m3u_url') or '').strip()
		epg_url = (self.get_setting('m3u_epg_url') or '').strip()
		enable_userbouquet = self._to_bool(self.get_setting('enable_userbouquet'))

		# M3U URL
		lines.append('◆ %s: %s' % (self._('M3U URL'), _shorten_url(m3u_url)))

		# EPG URL
		lines.append('◆ %s: %s' % (self._('XMLTV EPG URL'), _shorten_url(epg_url)))

		# Master toggle status
		if m3u_url:
			if enable_userbouquet:
				lines.append('◆ %s: %s' % (
					self._('Userbouquet export'), self._('enabled')))
			else:
				lines.append('◆ %s: %s' % (
					self._('Userbouquet export'), self._('disabled')))

		# last refresh timestamp (from data_path/m3u_last_refresh.stamp)
		try:
			stamp = data_path('m3u_last_refresh.stamp')
			if os.path.isfile(stamp):
				age = time.time() - os.path.getmtime(stamp)
				lines.append('◆ %s: %s' % (
					self._('Last M3U refresh'), self._fmt_age(age)))
			elif m3u_url:
				lines.append('◆ %s: %s' % (
					self._('Last M3U refresh'), self._('never')))
		except Exception:
			pass

		# last EPG inject timestamp (from m3u_epg_inject.stamp)
		# "(every X)" is true - the interval really schedules inject_epg_only
		# (schedule_epg_inject), it isn't only a gate.
		try:
			stamp = data_path('m3u_epg_inject.stamp')
			if os.path.isfile(stamp):
				age = time.time() - os.path.getmtime(stamp)
				# plus the inject interval
				interval_s = int(self.get_setting('m3u_epg_inject_interval') or 0)
				if interval_s > 0:
					if interval_s >= 86400:
						iv = '%dd' % (interval_s // 86400)
					else:
						iv = '%dh' % (interval_s // 3600)
					lines.append('◆ %s: %s (every %s)' % (
						self._('Last EPG inject'), self._fmt_age(age), iv))
				else:
					lines.append('◆ %s: %s' % (
						self._('Last EPG inject'), self._fmt_age(age)))
		except Exception:
			pass

		# Bouquet file presence
		try:
			ub_tv, ub_radio = _bouquet_files()
			tv_count = radio_count = 0
			if os.path.isfile(ub_tv):
				tv_count = _count_bouquet_channels(ub_tv)
			if os.path.isfile(ub_radio):
				radio_count = _count_bouquet_channels(ub_radio)
			if tv_count and radio_count:
				lines.append('◆ %s: %d TV + %d radio' % (
					self._('Bouquet file'), tv_count, radio_count))
			elif tv_count:
				lines.append('◆ %s: %d channels' % (
					self._('Bouquet file'), tv_count))
			elif radio_count:
				lines.append('◆ %s: %d radio channels' % (
					self._('Bouquet file'), radio_count))
		except Exception:
			pass

		return lines

	def _fmt_age(self, age_sec):
		"""Format age in seconds → human readable (e.g. '3h 24m ago')."""
		try:
			age = int(age_sec)
			if age < 60:
				return '%ds ago' % age
			if age < 3600:
				return '%dm ago' % (age // 60)
			if age < 86400:
				h = age // 3600
				m = (age % 3600) // 60
				return '%dh %dm ago' % (h, m)
			d = age // 86400
			h = (age % 86400) // 3600
			return '%dd %dh ago' % (d, h)
		except Exception:
			return '?'

	def action_show_paths(self):
		"""Shows the paths and the generated files."""
		ub_tv, ub_radio = _bouquet_files()
		paths = [
			(ub_tv, self._('M3U bouquet (TV)')),
			(ub_radio, self._('M3U bouquet (Radio)')),
			(DEFAULT_PICON_DIR, self._('Picon directory')),
			(data_path('m3u_sids.json'), self._('Stable SID map')),
			(data_path('m3u_picon_sources.json'), self._('Picon source index')),
			(data_path('m3u_last_refresh.stamp'),
			 self._('Last refresh stamp')),
			(data_path('m3u_epg_inject.stamp'),
			 self._('Last EPG inject stamp')),
		]

		lines = []
		for path, label in paths:
			exists = '✓' if os.path.exists(path) else '✗'
			lines.append('{} {}: {}'.format(exists, label, path))

		raise AddonInfoException('\n'.join(lines))

	# ------------------------------------------------------------------
	# Manager init + scheduler + settings notifier
	# ------------------------------------------------------------------

	def _schedule_timers(self, mgr):
		"""Schedules the periodic bouquet refresh (eTimer) + EPG inject (bgservice
		when available, otherwise eTimer/threading). Both schedule_* are idempotent -
		when they already run, nothing happens."""
		bgservice = getattr(self, 'bgservice', None)
		try:
			from enigma import eTimer
		except ImportError:
			# outside the Enigma2 environment (test) - fallback to threading
			eTimer = None
		try:
			mgr.schedule(etimer_class=eTimer)
		except Exception as e:
			try:
				self.log_error('[m3u] scheduler start failed: %s' % e)
			except Exception:
				pass
		try:
			mgr.schedule_epg_inject(etimer_class=eTimer, bgservice=bgservice)
		except Exception as e:
			try:
				self.log_error('[m3u] EPG scheduler start failed: %s' % e)
			except Exception:
				pass

	def _cleanup_if_files_present(self, mgr, where):
		"""Setting OFF path: when the generated files are still on disk, clean up
		(idempotent) and reload the Enigma2 bouquet cache.

		Runs in a daemon thread - it is called from the settings notifier in the GUI
		thread and the cleanup may take a while (deleting picons, reloading bouquets);
		the GUI must not freeze."""
		ub_tv, ub_radio = _bouquet_files()
		if not (os.path.isfile(ub_tv) or os.path.isfile(ub_radio)):
			return
		self.log_info('[m3u] %s: enable_userbouquet=OFF detected '
		              '+ generated files present — auto-cleanup' % where)
		# cancel the timers here (calling thread), not from the worker thread
		if not mgr.can_run():
			mgr.cancel_all()

		def _bg_cleanup():
			try:
				mgr.cleanup()
			except Exception as e:
				try:
					self.log_error('[m3u] %s: cleanup failed: %s' % (where, e))
				except Exception:
					pass
			# reload the Enigma2 bouquet cache so the changes are visible
			# in the UI right away without a restart
			try:
				from enigma import eDVBDB
				eDVBDB.getInstance().reloadBouquets()
				self.log_info('[m3u] %s: eDVBDB.reloadBouquets() OK' % where)
			except ImportError:
				pass
			except Exception as e:
				self.log_info('[m3u] %s: reloadBouquets failed: %s' % (where, e))

		t = threading.Thread(target=_bg_cleanup, name='M3UCleanup')
		t.daemon = True
		t.start()
		return t

	def _maybe_init_m3u_manager(self):
		"""Lazy init of M3URefreshManager. Returns the instance or None."""
		if self._m3u_manager is not None:
			return self._m3u_manager
		with self._m3u_lock:
			if self._m3u_manager is not None:
				return self._m3u_manager
			try:
				def _settings_get(key, default=None):
					try:
						# mapping: m3u_manager expects 'm3u_service_type' as a string
						# ('1'/'4097'/'5001'/'5002'/...), the plugin setting is the
						# ArchivCZSK 'player' type
						if key == 'm3u_service_type':
							migrate_player_name(self)
							pn = self.get_setting('player_name') or '0'
							return _player_name_to_service_type(pn)
						# m3u_manager.is_enabled() reads 'enable_m3u_source' (legacy key from
						# the TVH plugin); in e2m3u2bouquet the antik-style key is
						# 'enable_userbouquet'.
						if key == 'enable_m3u_source':
							key = 'enable_userbouquet'
						v = self.get_setting(key)
						if v is None or v == '':
							return default
						return v
					except Exception:
						return default

				def _m3u_log(*parts):
					msg = ' '.join(str(p) for p in parts)
					try:
						self.log_info('[m3u] ' + msg)
					except Exception:
						pass

				tvh_client = self._maybe_build_tvh_client()

				mgr = M3URefreshManager(
					settings_getter=_settings_get,
					log=_m3u_log,
					tvh_client=tvh_client,
					translate=self._,
				)

				# delayed retry after a failed fetch via the framework bgservice (eTimer
				# in the main thread, task in the BG worker); without bgservice the
				# manager helps itself with threading.Timer
				bgservice = getattr(self, 'bgservice', None)
				if bgservice is not None and hasattr(bgservice, 'run_delayed'):
					def _run_delayed(delay, fn):
						bgservice.run_delayed('m3u_refresh_retry', delay, None, fn)
					mgr.run_delayed = _run_delayed

				self._m3u_manager = mgr

				# auto-rebuild of the bouquet when the user changes one of these settings
				# (the same pattern as the framework BouquetXmlEpgGenerator in
				# tools_archivczsk/generator/bouquet_xmlepg.py).
				#
				# 'player_name' here makes sure that when the user changes the player
				# (Default/gstplayer/exteplayer3/DMM/DVB), the bouquet is regenerated with
				# the right service_type.
				# m3u_url/m3u_epg_url/enable_userbouquet are ONLY here (see __init__ for why
				# not in login_optional_settings_names).
				try:
					self.add_setting_change_notifier(
						_BOUQUET_SETTINGS, self._on_bouquet_settings_changed)
				except Exception:
					# the framework may not have add_setting_change_notifier (older versions) -
					# the auto-rebuild then fails silently
					pass

				# start of the periodic refresh scheduler by the m3u_refresh_interval
				# setting + the EPG inject.
				self._schedule_timers(mgr)

				return self._m3u_manager
			except Exception as e:
				try:
					self.log_error('[m3u] manager init failed: %s' % e)
				except Exception:
					pass
				return None

	def _on_bouquet_settings_changed(self, *args, **kwargs):
		"""Callback when the user changes a bouquet related setting in the UI.

		Starts a background refresh so the bouquet is regenerated with the new
		values (e.g. a new player_name -> new service_type).

		Detection of `enable_userbouquet` being switched off - when the setting is
		OFF and the generated files still exist, `mgr.cleanup()` runs, deletes them
		and removes the references from the master bouquet files.

		On a change of the M3U URL the TVH token client is derived again; after a
		cleanup (which cancels the timers) they are scheduled again when the export
		is enabled again.
		"""
		try:
			self.log_info('[m3u] bouquet settings changed (%s) — triggering refresh'
			              % (args[0] if args else '?'))
		except Exception:
			pass

		mgr = self._m3u_manager
		if mgr is None:
			return
		try:
			if args and args[0] == 'm3u_url':
				mgr.set_tvh_client(self._maybe_build_tvh_client())
			if mgr.is_enabled() and mgr.can_run():
				# setting ON path: refresh the bouquet with the new values
				mgr.refresh_async()
			else:
				# setting OFF path (enable_userbouquet toggled off):
				# clean up the orphaned bouquet files if they are still on disk.
				self._cleanup_if_files_present(mgr, 'settings-change')
		except Exception as e:
			try:
				self.log_error('[m3u] settings-change handler failed: %s' % e)
			except Exception:
				pass

		# re-schedule the periodic timers when the user changed the interval.
		# schedule_*() checks internally whether it already runs - to apply the
		# new interval, cancel first and then schedule again.
		try:
			mgr.cancel_all()
			if mgr.can_run():
				self._schedule_timers(mgr)
		except Exception as e:
			try:
				self.log_error('[m3u] scheduler re-schedule failed: %s' % e)
			except Exception:
				pass

	def _maybe_build_tvh_client(self):
		"""Returns the TVH token client when the M3U URL has the TVH URL format
		`http://host:port/playlist/auth/?auth=<token>`. Otherwise None.

		For TVH hosted M3U playlists the auth token is extracted from the URL itself
		and a TvhAuthTokenClient is created (token based access, no username/password
		needed). Used by m3u_tvh_enricher (channel tags for group-title, UUID for
		tvg-id).

		Standalone M3U use case (not a TVH URL): returns None, the manager runs
		without TVH enrichment.

		The framework returns `bool` for a type="bool" setting, not a string -
		`(True or '').lower()` failed with AttributeError and the except returned
		None (enrichment disabled exactly when it was ENABLED) and `False` passed as
		enabled. Now a proper bool coercion.
		"""
		try:
			# toggle settings - the user may explicitly disable the TVH enrichment
			v = self.get_setting('m3u_enrich_from_tvh')
			enrich = True if v is None or v == '' else self._to_bool(v)
			if not enrich:
				return None

			m3u_url = (self.get_setting('m3u_url') or '').strip()
			if not m3u_url:
				return None

			from .m3u_tvh_auth import build_token_client_from_url

			def _log(*parts):
				try:
					self.log_info('[m3u.tvh] ' + ' '.join(str(p) for p in parts))
				except Exception:
					pass

			return build_token_client_from_url(m3u_url, log=_log)
		except Exception:
			return None

	# ------------------------------------------------------------------

	def action_m3u_refresh_async(self):
		mgr = self._maybe_init_m3u_manager()
		if mgr is None or not mgr.is_enabled():
			raise AddonInfoException(self._(
				'M3U source is not configured. Open Settings to fill in M3U URL.'))
		mgr.refresh_async()
		raise AddonInfoException(self._('✓ M3U refresh started in background'))

	def action_m3u_picon_refresh(self):
		"""Full picon reset - deletes all picons of the addon (including categories
		no longer in the playlist) and downloads them again as part of a background
		refresh."""
		mgr = self._maybe_init_m3u_manager()
		if mgr is None or not mgr.is_enabled():
			raise AddonInfoException(self._(
				'M3U source is not configured. Open Settings to fill in M3U URL.'))
		mgr.full_picon_refresh()
		raise AddonInfoException(self._('✓ Picon reset + refresh started in background'))

	def action_m3u_inject_epg(self):
		# the EPG injection runs in the background (like in Tvheadend), because with
		# a big XMLTV (thousands of events) it may take several seconds and would
		# block the UI.
		mgr = self._maybe_init_m3u_manager()
		if mgr is None or not mgr.is_enabled():
			raise AddonInfoException(self._(
				'M3U source is not configured. Open Settings to fill in M3U URL.'))

		def _bg_inject():
			try:
				mgr.inject_epg_only()
			except Exception as e:
				try:
					self.log_error('[m3u] inject EPG failed: %s' % e)
				except Exception:
					pass

		_t = threading.Thread(target=_bg_inject, name='M3UInjectEPG')
		_t.daemon = True
		_t.start()
		raise AddonInfoException(self._('✓ EPG injection started in background'))

	def action_m3u_cleanup(self):
		mgr = self._maybe_init_m3u_manager()
		if mgr is None:
			# fallback without a manager - manual file delete
			removed = 0
			for fn in _bouquet_files():
				try:
					if os.path.isfile(fn):
						os.remove(fn)
						removed += 1
				except Exception:
					pass
			try:
				from enigma import eDVBDB
				eDVBDB.getInstance().reloadBouquets()
			except Exception:
				pass
			raise AddonInfoException(
				self._('✓ Removed M3U bouquet files: {}').format(removed))

		try:
			stats = mgr.cleanup()
			# a manual cleanup with the export enabled must not leave the scheduler
			# dead - the timers stay / are restored
			if mgr.can_run():
				self._schedule_timers(mgr)
			if stats and stats.get('deferred'):
				raise AddonInfoException(self._(
					'M3U cleanup queued — a refresh is running, it will finish first'))
			if stats:
				raise AddonInfoException(
					self._('✓ M3U cleanup done: {}').format(stats))
			else:
				raise AddonInfoException(self._('Cleanup returned no stats'))
		except AddonInfoException:
			raise
		except Exception as e:
			raise AddonErrorException(self._('Cleanup failed: {}').format(e))
