# -*- coding: utf-8 -*-
"""
TvheadendContentProvider - main provider for ArchivCZSK.

Compatibility: Python 2.7 + Python 3.x
Primarily tested on OpenATV / Python 3.

Implements:
    - the login() method (not a login in root/the constructor)
  - login_settings_names / login_optional_settings_names
    - _maybe_cleanup_poster_cache() called only from login() (not from __init__)
    - bouquet/EPG export via BouquetXmlEpgGenerator with a TTL stamp
    - a Python 2 compatible fallback with a user friendly error
"""

from __future__ import absolute_import, unicode_literals, print_function


from tools_archivczsk.contentprovider.provider import CommonContentProvider

# _I is always available in tools_archivczsk.string_utils (guaranteed dependency).

# tools.archivczsk is an explicit dependency in addon.xml - strip_accents is
# always available, no fallback needed.

from .tvheadend import Tvheadend
from .diagnostics import DiagnosticsMixin
from .live import LiveMixin
from .tvh_actions import ActionsMixin
from .dvr import DvrMixin
from .tvh_connection import ConnectionMixin

try:
	from .bouquet import TvheadendBouquetXmlEpgGenerator
except Exception:
	TvheadendBouquetXmlEpgGenerator = None

# The M3U feature lives in the separate addon plugin.video.e2m3u2bouquet.


# --------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------
# stamp files are stored in the persistent data dir instead of /tmp, so they
# survive an E2 reboot (otherwise all TTL gates reset on reboot).
# The picon cache stays in /tmp because it can be regenerated and tmpfs is fast.

from ._watched_history import _load_watched_history
from ._common import ProfileState
from ._player import migrate_player_name, dvb_player_selected


from .classifier import (
	# categories
	_CAT_LABELS_ORDER,
	# display labels of the subcategories (movie subgenres)
	# subcategory registry for the generic dispatch (Sport, News, Shows, Kids, ...)
	# regex patterns (used in the provider menu rendering for series detection)
	# helpers
	# classification functions
)

class TvheadendContentProvider(DiagnosticsMixin, LiveMixin, ActionsMixin, DvrMixin, ConnectionMixin, CommonContentProvider):

	# Disneyplus-style: login_settings_names isn't used (it blocks root() with
	# empty values). Instead login() checks the required settings manually and
	# calls show_info() like disneyplus.
	#
	# login_optional_settings_names = the framework calls login_data_changed()
	# when the user changes one of these settings (re-login auto trigger).
	login_settings_names = tuple()
	login_optional_settings_names = (
		# 'connection_mode' and 'htsp_port' are here because their change must
		# trigger a re-login, otherwise switching HTTP/HTSP would take effect only
		# after a GUI restart.
		'host', 'port', 'use_https',
		'username', 'password',
		'http_auth_mode',
		'connection_mode', 'htsp_port',
		'profile', 'loading_timeout',
	)

	def __init__(self, *args, **kwargs):
		CommonContentProvider.__init__(self, *args, **kwargs)
		# state and data files of this configuration profile (see ProfileState)
		self.pstate = ProfileState(self)
		# ArchivCZSK 4.0 player list - one-time conversion of the old DVB value (see _player.py)
		migrate_player_name(self)
		self.tvh = Tvheadend(self)
		self._bouquet_gen = None
		# flag for a forced EPG injection once per plugin run. After a GUI /
		# Enigma2 restart the provider is re-initialised, so the flag resets to
		# False -> the start injection runs again. That fulfils "EPG injection
		# always after a GUI/E2 restart".
		self._epg_injected_this_boot = False
		# set by shutdown(): background threads of this instance stop
		self.closed = False
		# register log callbacks in the sub-modules so their diagnostics go to
		# archivCZSK.log. Python logging.getLogger in the plugin does NOT get to
		# archivCZSK.log - the framework captures only cp.log_info() /
		# cp.log_debug() calls.
		try:
			from . import imdb_lookup as _imdb_mod
			if hasattr(_imdb_mod, 'set_log_callback'):
				_imdb_mod.set_log_callback(self.log_info)
			if hasattr(_imdb_mod, 'set_log_debug_callback'):
				_imdb_mod.set_log_debug_callback(self.log_debug)
		except Exception:
			pass
		try:
			from . import classifier as _cls_mod
			if hasattr(_cls_mod, 'set_log_callback'):
				_cls_mod.set_log_callback(self.log_info)
		except Exception:
			pass

	def shutdown(self):
		"""Called by ArchivCZSK when the addon is closed or reloaded (after an update).
		Without it the watchdog timer and the threads of the old instance keep running
		next to the new one."""
		self.closed = True
		state = self.pstate
		try:
			timer = state.watchdog.get('timer')
			if timer is not None and hasattr(timer, 'stop'):
				timer.stop()
		except Exception:
			pass
		for ev in (state.watchdog.get('stop_event'), state.fast_recovery.get('stop_event')):
			if ev is not None:
				ev.set()
		state.watchdog['timer'] = None
		state.watchdog['started'] = False

	# ------------------------------------------------------------------
	# login() - called automatically on start and after a settings change
	# ------------------------------------------------------------------

	def log_info(self, msg):
		"""Silences the framework per-channel EPG export spam ('Exporting EPG
		for channel: ...') by moving it to DEBUG. EnigmaEpgGenerator logs this
		string via cp.log_info for EVERY channel on the EPG export (hundreds of
		lines). Other log_info messages pass unchanged."""
		try:
			if msg.startswith('Exporting EPG for channel:'):
				return self.log_debug(msg)
		except Exception:
			pass
		# not super(): in the developer mode ArchivCZSK reloads the modules and the name of
		# the class then means another class than the one of this running instance
		return CommonContentProvider.log_info(self, msg)

	def _player_settings(self):
		return {
			'user-agent': 'VLC/3.0.20 LibVLC/3.0.20',
			'extra-headers': {}
		}

	def _dvb_player_selected(self):
		"""True when DVB is selected as the userbouquet player ("4") - live channels started
		from the addon menu then use the native DVB player too."""
		return dvb_player_selected(self)

	# ------------------------------------------------------------------
	# root() - main menu
	# ------------------------------------------------------------------

	def root(self):
		"""Root menu - contextual:
		- nothing configured        -> the framework shows the info dialog itself
		                               (login_settings_names check) - root() isn't
		                               called at all
		- TVH temporarily unreachable -> a short error message + Retry item
		- TVH login OK              -> Live TV + Archive + Settings
		"""
		tvh_ok = self._check_tvh_silent()
		_, tvh_reason, tvh_err = self.get_tvh_state()

		# distinguish the states:
		# - not_configured (reason): handled by the framework via login_settings_names
		# - unreachable (reason): a short info message + Retry item
		#   + Settings folder
		if not tvh_ok:
			if tvh_reason == 'unreachable':
				# the TVH credentials are filled but check_login failed. Instead of a
				# modal dialog (which blocked the GUI for 3s) informative items are added
				# directly to the menu - the user sees the core of the error (multi-line)
				# and can press retry right away, with a user friendly hint for typical
				# errors. When a hint matched, the raw error detail is NOT shown (a
				# confusing duplicate); the raw error is available via Settings ->
				# "Test TVH login / connection".
				self.add_dir(self._("⟳ Retry TVH connection"),
				             cmd=self.action_retry_tvh_root,
				             info_labels={'title': self._("Retry")})
				self.add_dir(self._("TVH temporarily unreachable. "
				                    "Auto-recovery polling in background."),
				             cmd=self.action_retry_tvh_root,
				             info_labels={'title': self._("TVH status")})
				hint = self._guess_tvh_error_hint(tvh_err)
				if hint:
					self.add_dir(hint,
					             cmd=self.settings_menu,
					             info_labels={'title': self._("Open settings")})
				else:
					# no hint matched -> show the raw multi-line error
					self._render_tvh_error_lines(tvh_err)
				self.add_dir(self._("Settings"),
				             cmd=self.settings_menu,
				             info_labels={'title': self._("Settings")})
				return

			# not_configured (missing host/user/pass) -> the framework already showed
			# the auto-info dialog via the login_settings_names check before this
			# branch is reached. Just return here - root() stays empty.
			return

		if tvh_ok:
			# the framework default `add_search_dir()` keeps the search history:
			#   [New search - magnifier]   <- 1 click -> keyboard popup
			#   <previous search>          <- 1 click -> direct search
			#   ...
			# Default 10 history entries (config 'keep-searches'). The framework manages
			# add/remove/edit of the previous ones - no own code needed.
			# Trade-off: 2 clicks for a new search (magnifier -> "New search" ->
			# keyboard). Repeated searches (the typical use case) take 1 click.
			try:
				# one short request - the archive is not loaded for the main menu
				dvr_entries_count = self.tvh.get_dvr_count()
				if dvr_entries_count > 0:
					self.add_search_dir(
						title=self._("Search archive"))
			except Exception as _e:
				try:
					self.log_info('[plugin.tvheadend]add_search_dir failed: %s' % _e)
				except Exception:
					pass

			self.add_dir(self._("Live TV"),
			             cmd=self.live_root,
			             info_labels={'title': self._("Live TV")})
			self.add_dir(self._("Archive"),
			             cmd=self.archive_channels,
			             info_labels={'title': self._("Archive")})

			# top-level categories (Movies/Series/Sport/...)
			# An item is added only when the category has at least 1 record.
			# HTSP: DVR from the prefetch cache; when it hasn't finished yet, the
			# categories appear on the next opening (after the prefetch / TTL).
			try:
				# all genre sections are offered without loading the archive: the main menu
				# must open at once even with tens of thousands of recordings. The list of
				# recordings is loaded (and sorted into genres) when a section is opened.
				for cat_id, label_base in _CAT_LABELS_ORDER:
					if dvr_entries_count <= 0:
						break
					self.add_dir(self._(label_base),
					             info_labels={'title': self._(label_base)},
					             cmd=self.archive_by_category,
					             cat_id=cat_id)
			except Exception as _e:
				try:
					self.log_info('[Tvheadend] root: dvr classify '
					      'failed (skipping categories): %s' % _e)
				except Exception:
					pass

			# "Recently watched" - a shortcut to the recently opened DVR recordings
			# (max 50). Tracked via the play_dvr() hook. The item is shown only when
			# the history has at least 1 entry. Placement: after the genre categories
			# and before Settings (the logical place for "quick jump to recently
			# watched").
			try:
				_wh = _load_watched_history(self.pstate)
				if _wh:
					self.add_dir(self._("Recently watched"),
					             cmd=self.recently_watched,
					             info_labels={'title': self._("Recently watched")})
			except Exception:
				pass

		# Settings folder always accessible (the user needs it even when TVH failed).
		self.add_dir(self._("Settings"),
		             cmd=self.settings_menu,
		             info_labels={'title': self._("Settings")})
