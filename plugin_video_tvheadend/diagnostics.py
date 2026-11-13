# -*- coding: utf-8 -*-
"""
DiagnosticsMixin - settings, status, diagnostics, stats.

Menu/action methods for the settings and diagnostics. The mixin is attached to
TvheadendContentProvider via inheritance; all self.* references are resolved at
runtime in the assembled class.
Compatibility: Python 2.7 + Python 3.x
"""

from __future__ import absolute_import, unicode_literals, print_function

import os
import sys
import time
from datetime import datetime

from ._common import pstate_of
from ._watched_history import _set_watched_position


class DiagnosticsMixin(object):
	def settings_menu(self):
		"""Main Settings menu:
		status info (TVH server, picon cache, EPG last inject, ...)
		+ TVH actions (refresh, EPG inject, picons, test login).
		"""
		tvh_ok = self._check_tvh_silent()

		# --- status section (always) ---
		for line in self._build_status_lines():
			self.add_dir(line, cmd=self.settings_menu,
			             info_labels={'title': line})

		# --- TVH section (only when TVH is configured and logged in) ---
		if tvh_ok:
			self.add_dir("─" * 32, cmd=self.settings_menu,
			             info_labels={'title': self._("Tvheadend Actions")})

			self.add_dir(self._("Refresh TVH bouquet + XML EPG now"),
			             cmd=self.action_tvh_bouquet_refresh,
			             info_labels={'title': self._("Refresh TVH bouquet")})
			# no "Inject EPG now" menu item - the framework triggers the EPG inject
			# after every bouquet refresh, so "Refresh TVH bouquet + XML EPG now"
			# does both.
			self.add_dir(self._("Download TVH picons now"),
			             cmd=self.action_tvh_picons,
			             info_labels={'title': self._("TVH picons")})
			# full refresh - deletes the old TVH picons and downloads them again
			# (to update logos changed on the server).
			self.add_dir(self._("Force re-download all TVH picons (delete + fresh)"),
			             cmd=self.action_tvh_picons_full_refresh,
			             info_labels={'title': self._("Full picon refresh")})
			# button to clear the 404 negative cache. Useful when the user fixes
			# broken icons in the TVH webUI and wants an immediate retry instead of
			# waiting 1h for the auto-expire.
			self.add_dir(self._("Clear 404 picon cache (retry broken icons)"),
			             cmd=self.action_clear_picon_404_cache,
			             info_labels={'title': self._("Clear 404 cache")})
			self.add_dir(self._("Invalidate TVH channel cache"),
			             cmd=self.action_tvh_invalidate_cache,
			             info_labels={'title': self._("Clear TVH cache")})
			self.add_dir(self._("Test TVH login / connection"),
			             cmd=self.action_tvh_test_login,
			             info_labels={'title': self._("Test login")})

		# --- diagnostics (always, but relevant items) ---
		self.add_dir("─" * 32, cmd=self.settings_menu,
		             info_labels={'title': self._("Diagnostics")})


		# show paths - always useful
		self.add_dir(self._("Show paths and generated files"),
		             cmd=self.action_show_paths,
		             info_labels={'title': self._("Paths")})

	# ------------------------------------------------------------------
	# Status info for the Settings menu
	# ------------------------------------------------------------------


	def _build_status_lines(self):
		"""Returns the list of status lines for the top of the Settings menu."""
		lines = []

		def _fmt_age(stamp_path):
			try:
				t = int(os.path.getmtime(stamp_path))
				dt = datetime.fromtimestamp(t).strftime('%d.%m.%Y %H:%M')
				age = int(time.time()) - t
				if age < 60:
					age_s = "%ds" % age
				elif age < 3600:
					age_s = "%dm" % (age // 60)
				elif age < 86400:
					age_s = "%dh %dm" % (age // 3600, (age % 3600) // 60)
				else:
					age_s = "%dd" % (age // 86400)
				return "%s (%s ago)" % (dt, age_s)
			except Exception:
				return self._("never")

		tvh_ok = self._check_tvh_silent()

		# TVH connection - only when configured
		if tvh_ok:
			try:
				host = self.get_setting('host') or '127.0.0.1'
				port = self.get_setting('port') or '9981'
				lines.append("◆ %s: %s:%s" %
				             (self._("TVH server"), host, port))
			except Exception:
				pass

			# TVH bouquet refresh stamp
			try:
				lines.append("◆ %s: %s" %
				             (self._("Last TVH bouquet refresh"),
				              _fmt_age(pstate_of(self).bouquet_refresh_stamp)))
			except Exception:
				pass

			# no EPG inject status line - the framework auto-triggers the EPG inject
			# after every bouquet refresh, so "Last bouquet refresh" implicitly covers
			# the EPG too.

			# number of broken-icon channels (404 cache)
			try:
				from ._picons import _picon_404_count
				cnt = _picon_404_count()
				if cnt > 0:
					lines.append("◆ %s: %d" %
					             (self._("Picons with broken icons (404 cache)"),
					              cnt))
			except Exception:
				pass

		# when nothing is configured, show at least a hint
		if not tvh_ok:
			lines.append("◆ %s" %
			             self._("Configure TVH credentials in plugin settings"))

		return lines

	# ------------------------------------------------------------------
	# Action callbacks
	# ------------------------------------------------------------------






	def action_retry_tvh_root(self):
		"""User retry - invalidate the cache + re-render root.

		Called from the root() retry item and from live_root() on transient failures.
		After pressing it another root() call follows, which does a fresh
		check_login (cache=0 after the invalidate).

		Also cancels a possibly running fast-recovery poll (a manual check is done
		now, no need to run in parallel).
		"""
		try:
			self._invalidate_tvh_login_cache()
			# the own TVH auth cache (separate from _TVH_LOGIN_CACHE) is reset too
			self.tvh.invalidate_auth_cache()
		except Exception:
			pass
		# cancel the fast-recovery poll if it runs
		try:
			ev = pstate_of(self).fast_recovery.get('stop_event')
			if ev is not None and pstate_of(self).fast_recovery.get('running'):
				ev.set()
		except Exception:
			pass
		# re-render the root menu - adds the new items to the same "page"
		# (the framework takes them as the return content of action_*)
		self.root()

	# ------------------------------------------------------------------
	# Settings menu - manual actions (refresh TVH/EPG/picons, status, etc.)
	# ------------------------------------------------------------------


	def action_tvh_test_login(self):
		"""Tests the TVH login + shows information about the server."""
		try:
			self.tvh.check_login()
			# try get_channels to verify the permissions
			chs = self.tvh.get_channels(force=True)
			tags = self.tvh.get_tags()
			self.add_dir(self._("✓ TVH login successful"),
			             cmd=self.settings_menu)
			self.add_dir(self._("Channels: ") + str(len(chs or [])),
			             cmd=self.settings_menu)
			self.add_dir(self._("Tags: ") + str(len(tags or [])),
			             cmd=self.settings_menu)
		except Exception as e:
			self.add_dir(self._("✗ Login failed: ") + str(e),
			             cmd=self.settings_menu)
		self.add_dir(self._("« Back"), cmd=self.settings_menu)



	def action_show_paths(self):
		"""Shows the paths of the generated files + their sizes."""
		paths_to_check = [
			('/etc/enigma2/bouquets.tv', self._("Bouquets index")),
			('/usr/share/enigma2/picon', self._("Picon directory")),
			# the stamps are in the persistent data dir, not in /tmp
			(pstate_of(self).data_path('tvh_bouquet_refresh.stamp'),
				self._("TVH refresh stamp")),
			# stable channel SIDs + picon source index
			(pstate_of(self).data_path('bouquet_sids.json'), self._("Channel SID map")),
			(pstate_of(self).data_path('picon_sources.json'), self._("Picon source index")),
			# plugin data directory - shows an overview
			(pstate_of(self).data_dir, self._("Plugin data dir")),
			# ArchivCZSK common log
			('/tmp/archivCZSK.log', self._("ArchivCZSK log")),
		]
		for path, label in paths_to_check:
			if os.path.exists(path):
				try:
					if os.path.isdir(path):
						count = sum(1 for _ in os.listdir(path)
						            if not _.startswith('.'))
						info = "%s (%d items)" % (path, count)
					else:
						sz = os.path.getsize(path)
						if sz > 1024 * 1024:
							sz_str = "%.1fMB" % (sz / 1024.0 / 1024.0)
						elif sz > 1024:
							sz_str = "%.1fKB" % (sz / 1024.0)
						else:
							sz_str = "%dB" % sz
						info = "%s (%s)" % (path, sz_str)
					self.add_dir("✓ " + label + ": " + info,
					             cmd=self.settings_menu)
				except Exception:
					self.add_dir("? " + label + ": " + path,
					             cmd=self.settings_menu)
			else:
				self.add_dir("✗ " + label + ": " + path + self._(" (missing)"),
				             cmd=self.settings_menu)
		self.add_dir(self._("« Back"), cmd=self.settings_menu)

	# ------------------------------------------------------------------
	# LIVE
	# ------------------------------------------------------------------


	def stats(self, data_item, action, duration=None, position=None, **extra_params):
		"""ArchivCZSK framework callback after the playback ends. On action=='end' /
		'next' the framework gives position (seconds where the playback stopped) and
		duration (total length).

		Stored into watched_history.json so that _is_fully_watched() can mark the
		entry with a star in the archive listing and _get_watched_position() can
		offer a resume on the next play.

		Auto-clear: when the position exceeds 95 % of the duration, _set_watched_position
		resets the position (film finished, the next play starts from the beginning -
		but the star marker stays because the duration is kept).
		"""
		try:
			if not isinstance(data_item, dict):
				return
			action_lower = (action or '').lower()
			if action_lower not in ('end', 'next'):
				return
			# check the setting (the user may have the tracking completely disabled)
			try:
				save_resume = self.get_setting('save_last_play_pos')
				save_resume = bool(save_resume) if isinstance(save_resume, bool) \
					else str(save_resume).strip().lower() in ('true', '1', 'yes')
			except Exception:
				save_resume = True
			if not save_resume:
				return
			_set_watched_position(data_item, position, duration, self.pstate)
		except Exception:
			# defensive - the stats() callback must never crash the plugin,
			# it is a non-critical feature.
			try:
				self.log_info('stats() callback failed (silently): %s' % sys.exc_info()[1])
			except Exception:
				pass

	# ------------------------------------------------------------------
	# get_url_by_channel_key - called from the HTTP handler and the bouquet generator
	# ------------------------------------------------------------------
