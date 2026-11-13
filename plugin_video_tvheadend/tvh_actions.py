# -*- coding: utf-8 -*-
"""
ActionsMixin - user actions and service triggers of the Tvheadend plugin.

Contains the manual actions of the Settings menu (bouquet refresh, picons, cache
invalidation, cleaning the picon 404 cache) and internal triggers
(_maybe_auto_refresh_bouquet, _maybe_trigger_exports) called on login.

The state (_*_STAMP) are read-only paths to the stamp files from _common; the
methods only read / write them on disk (os.path.getmtime / open / os.utime), they
don't rebind them. Background threads (_bg_*) and the picon 404 helpers are
nested/local imports and travel with the methods.
Compatibility: Python 2.7 + Python 3.x
"""

from __future__ import absolute_import, unicode_literals, print_function

import os
import time

from ._common import pstate_of, _EXPORT_TRIGGER_TTL_SEC
from .classifier import _invalidate_classify_cache

# mirror of the provider: the bouquet generator is optional (graceful degradation
# when the .bouquet module fails to import). Action methods guard with
# `... and TvheadendBouquetXmlEpgGenerator is not None`.
try:
	from .bouquet import TvheadendBouquetXmlEpgGenerator
except Exception:
	TvheadendBouquetXmlEpgGenerator = None


class ActionsMixin(object):
	def _maybe_auto_refresh_bouquet(self):
		"""Refreshes the bouquet automatically when the set interval has elapsed.

		The stamp is written only AFTER the refresh started successfully.
		Writing it before the call meant that on a failure (TVH temporarily
		unavailable) the next attempt was postponed by the whole interval and the
		bouquet stayed outdated "forever". On a failure a "retry stamp" with a
		short interval (5 minutes) is written, so the auto-retry runs soon when TVH
		comes back.
		"""
		if self._bouquet_gen is None:
			return
		try:
			interval = int(self.get_setting('bouquet_refresh_interval') or 0)
			if interval <= 0:
				return
			now = int(time.time())
			last = 0
			try:
				last = int(os.path.getmtime(pstate_of(self).bouquet_refresh_stamp))
			except Exception:
				pass
			# with the retry stamp (mtime in the future via a touch trick would be
			# more complex - keep it simple: last mtime + interval).
			if last and (now - last) < interval:
				return

			# check TVH BEFORE calling the refresh - when TVH is down,
			# only reschedule logically and try in 5 minutes.
			if not self._check_tvh_silent():
				# set the stamp so the next attempt is in 5 min
				retry_at = now - interval + 300
				try:
					os.utime(pstate_of(self).bouquet_refresh_stamp, (retry_at, retry_at))
				except Exception:
					try:
						with open(pstate_of(self).bouquet_refresh_stamp, 'w') as f:
							f.write(str(retry_at))
					except Exception:
						pass
				return

			# start the refresh - the task runs in the background.
			# bouquet_settings_changed chains refresh_bouquet -> refresh_xmlepg, so
			# the cyclic auto-refresh renews the EPG too (not only the channels).
			try:
				self._bouquet_gen.bouquet_settings_changed('interval_trigger', None)
				# scheduled successfully -> stamp now
				try:
					with open(pstate_of(self).bouquet_refresh_stamp, 'w') as f:
						f.write(str(now))
				except Exception:
					pass
			except Exception as e:
				try:
					self.log_info('[plugin.tvheadend]auto-refresh bouquet failed: %s' % e)
				except Exception:
					pass
				# retry in 5 min
				retry_at = now - interval + 300
				try:
					with open(pstate_of(self).bouquet_refresh_stamp, 'w') as f:
						f.write(str(retry_at))
					os.utime(pstate_of(self).bouquet_refresh_stamp, (retry_at, retry_at))
				except Exception:
					pass
		except Exception:
			pass

	# No own EPG auto-inject: the framework `BouquetXmlEpgGenerator` calls
	# `refresh_xmlepg()` every 4 hours in its internal bgservice loop + on every
	# settings change.


	def _maybe_trigger_exports(self, silent=False):
		"""
		Starts the bouquet + EPG refresh in the background.
		On a silent login (HTTP handler) it runs at most once per _EXPORT_TRIGGER_TTL_SEC.
		"""
		if self._bouquet_gen is None:
			return

		if silent:
			try:
				now  = int(time.time())
				last = 0
				try:
					last = int(os.path.getmtime(pstate_of(self).export_trigger_stamp))
				except Exception:
					pass
				if last and (now - last) < int(_EXPORT_TRIGGER_TTL_SEC):
					return
				# write the stamp before the start - protection against request bursts
				try:
					with open(pstate_of(self).export_trigger_stamp, 'w') as f:
						f.write(str(now))
				except Exception:
					return
			except Exception:
				return

		# *_start() only schedule tasks - they don't block the GUI.
		# The right framework path is bouquet_settings_changed(), which reliably
		# chains refresh_bouquet -> (callback) -> refresh_xmlepg; the fallback is
		# refresh_xmlepg_start(), which the framework has.
		try:
			self._bouquet_gen.bouquet_settings_changed('manual_trigger', None)
		except Exception as e:
			try:
				self.log_error('[Tvheadend.bouquet] bouquet_settings_changed '
				               'failed (%s) - trying refresh_xmlepg_start only' % e)
			except Exception:
				pass
			try:
				self._bouquet_gen.refresh_xmlepg_start(force=True)
			except Exception:
				pass

	# ------------------------------------------------------------------
	# Helpers
	# ------------------------------------------------------------------


	def action_tvh_bouquet_refresh(self):
		"""Manually starts a FULL TVH bouquet + XML EPG refresh.

		Calls the overridden `refresh_bouquet()` and invalidates the bouquet cache.

		A full refresh like the one for picons - before generating it deletes the
		channel cache + the old userbouquet files, so the channel list is loaded
		fresh from the server and the bouquet is generated from scratch (not only
		overwritten). Otherwise, when the channels on the TVH server changed (a
		channel added/removed, order changed), the refresh could keep old data
		because of the channel cache or the checksum heuristic. Steps:
		    1. invalidate the channel cache (fresh fetch from the server)
		    2. delete the existing TVH userbouquet files (.tv + .radio)
		    3. clear the bouquet cache + reset _channels in the generator
		    4. generate again via refresh_bouquet (including download_picons)
		Runs in the background so the UI doesn't freeze.
		"""
		if not self._check_tvh_silent():
			self.add_dir(self._("✗ TVH login failed - check settings"),
			             cmd=self.settings_menu)
			return
		if self._bouquet_gen is None:
			self.add_dir(self._("✗ Bouquet generator not initialised"),
			             cmd=self.settings_menu)
			return
		try:
			import threading as _threading

			def _bg_full_refresh():
				try:
					# 1) delete the TVH channel cache - fresh fetch from the server
					try:
						self.tvh.invalidate_channels_cache()
					except Exception:
						pass
					try:
						_invalidate_classify_cache(self.pstate.dvr_classify_cache)
					except Exception:
						pass

					# 2) delete the existing TVH userbouquet files so they are
					#    generated from scratch (not overwritten). The framework
					#    creates them again in refresh_bouquet.
					base = "/etc/enigma2"
					# only the files of this configuration profile
					for fn, _ctype in self._bouquet_gen._own_bouquet_files():
						p = os.path.join(base, fn)
						try:
							if os.path.isfile(p):
								os.remove(p)
								self.log_info('[Tvheadend.bouquet] full_refresh: '
								              'removed %s' % fn)
						except Exception as _e:
							self.log_error('[Tvheadend.bouquet] full_refresh: '
							               'cannot remove %s: %s' % (fn, _e))

					# 3) clear the bouquet cache + stamp + reset _channels
					try:
						if os.path.exists(pstate_of(self).bouquet_refresh_stamp):
							os.remove(pstate_of(self).bouquet_refresh_stamp)
					except Exception:
						pass
					try:
						self.save_cached_data('bouquet', {})
					except Exception:
						pass
					# force a fresh load of the channels from the server. load_channel_list
					# is atomic - it builds locally and assigns at once, so there is no
					# race with an empty _channels.
					try:
						self._bouquet_gen.load_channel_list()
					except Exception:
						pass

					# 4) generate again (including download_picons)
					self._bouquet_gen.refresh_bouquet()

					# 5) the manual full refresh must trigger the EPG injection too - the
					# automatic framework chains refresh_xmlepg after refresh_bouquet via a
					# callback, but this manual path bypasses it. Explicit call
					# (force=True, because the checksum may not have changed).
					try:
						self._bouquet_gen.refresh_xmlepg(force=True)
						self.log_info('[Tvheadend.bouquet] full_refresh: XML EPG injection finished')
					except Exception as _epg_e:
						self.log_error('[Tvheadend.bouquet] full_refresh: EPG injection failed: %s' % _epg_e)

					# write a new stamp
					try:
						with open(pstate_of(self).bouquet_refresh_stamp, 'w') as f:
							f.write(str(int(time.time())))
					except Exception:
						pass

					self.log_info('[Tvheadend.bouquet] full_refresh: done')
				except Exception as _e:
					try:
						self.log_error('[Tvheadend.bouquet] manual full_refresh failed: %s' % _e)
					except Exception:
						pass

			_t = _threading.Thread(target=_bg_full_refresh, name='TVHBouquetFullRefresh')
			_t.daemon = True
			_t.start()

			self.add_dir(self._("✓ Full TVH bouquet refresh started in background "
			                    "(fresh channels + regenerate)"),
			             cmd=self.settings_menu)
			self.add_dir(self._("Progress: see /tmp/archivCZSK.log "
			                    "(filter '[Tvheadend.bouquet')"),
			             cmd=self.settings_menu)
		except Exception as e:
			self.add_dir(self._("✗ Error: ") + str(e),
			             cmd=self.settings_menu)
		self.add_dir(self._("« Back"), cmd=self.settings_menu)


	def action_tvh_picons(self):
		"""Manually starts the download of the TVH picons.

		The picon flow has two parallel channels:
		    1) /tmp/ cache for the internal menu rendering via make_icon_url()
		          - downloads the TVH imagecache to /tmp/ via init_picons_async().
		    2) /usr/share/enigma2/picon/ for the E2 skins via the bouquet refresh
		          (_remap_picons_to_bouquet in _bouquet_picons.py).

		The manual action starts both - (1) directly via init_picons_async,
		(2) a forced bouquet refresh, which downloads the picons in a background thread.

		The bouquet cache is invalidated and the overridden `refresh_bouquet()` is
		called directly - otherwise, when the picon files were deleted from
		/usr/share/enigma2/picon/ but the channel checksum didn't change, the
		framework `refresh_bouquet` skipped the generation (and so the picon
		download) and the Enigma2 picon dir stayed empty. This keeps the correct
		SRP-based picon naming (the same code as in the auto-generation), so the
		picons always match the userbouquet.
		"""
		if not self._check_tvh_silent():
			self.add_dir(self._("✗ TVH login failed - check settings"),
			             cmd=self.settings_menu)
			return
		try:
			# fresh channel list (new channels in TVH), otherwise the bouquet and
			# the picons would be generated from the cache (HTSP meta up to 10 min)
			try:
				self.tvh.invalidate_channels_cache()
			except Exception:
				pass
			# (1) /tmp/ cache update for the menu rendering
			self.tvh.init_picons_async()

			# (2) bouquet picon download - only when enable_picons=true
			if self._bouquet_gen is None and TvheadendBouquetXmlEpgGenerator is not None:
				try:
					self._bouquet_gen = TvheadendBouquetXmlEpgGenerator(self)
				except Exception:
					self._bouquet_gen = None
			if (self._bouquet_gen is not None
			    and self._bouquet_gen.get_setting('enable_picons')):
				try:
					# invalidate the bouquet cache so the framework refresh_bouquet
					# really runs (including the picon stage), even when the channel
					# checksum didn't change. Without it the framework SKIPS the
					# generation when cks.get(channel_type) == checksum.
					try:
						self.log_debug('[Tvheadend.debug] invalidating bouquet cache to force regenerate')
						self.save_cached_data('bouquet', {})
					except Exception as _e:
						self.log_debug('[Tvheadend.debug] cache invalidation failed: %s' % _e)

					# call refresh_bouquet() (our override) directly - it generates
					# the userbouquet + downloads the picons when enable_picons=True.
					# Run in a background thread so the UI doesn't freeze.
					import threading as _threading

					def _bg_refresh():
						try:
							self._bouquet_gen.refresh_bouquet()
						except Exception as _e:
							try:
								self.log_error('[Tvheadend.picons] manual refresh_bouquet failed: %s' % _e)
							except Exception:
								pass

					_t = _threading.Thread(target=_bg_refresh)
					_t.daemon = True
					_t.start()

					self.add_dir(self._("✓ Bouquet refresh + TVH picon download started in background"),
					             cmd=self.settings_menu)
				except Exception as e:
					self.add_dir(self._("✓ TVH picon /tmp cache update started "
					                    "(framework download skipped: %s)") % str(e),
					             cmd=self.settings_menu)
			else:
				self.add_dir(self._("✓ TVH picon /tmp cache update started "
				                    "(framework download disabled — enable 'Automatically "
				                    "download picons' in Userbouquet settings)"),
				             cmd=self.settings_menu)
			# logs go to /tmp/archivCZSK.log via the framework,
			# not to an own file
			self.add_dir(self._("Progress: see /tmp/archivCZSK.log "
			                    "(filter '[plugin.tvheadend')"),
			             cmd=self.settings_menu)
		except Exception as e:
			self.add_dir(self._("✗ Error: ") + str(e),
			             cmd=self.settings_menu)
		self.add_dir(self._("« Back"), cmd=self.settings_menu)

	# No manual EPG injection action - the framework `BouquetXmlEpgGenerator`
	# triggers the EPG inject after every bouquet refresh, so
	# `action_tvh_bouquet_refresh` does both.


	def action_tvh_invalidate_cache(self):
		"""Deletes the TVH channel cache - useful after adding/changing channels in TVH."""
		try:
			self.tvh.invalidate_channels_cache()
			# clear the DVR classification cache too (otherwise its content would stay
			# stale for 60s even though the channels changed)
			try:
				_invalidate_classify_cache(self.pstate.dvr_classify_cache)
			except Exception:
				pass
			self.add_dir(self._("✓ TVH channel cache cleared"),
			             cmd=self.settings_menu)
			self.add_dir(self._("Next channel listing will fetch fresh data"),
			             cmd=self.settings_menu)
		except Exception as e:
			self.add_dir(self._("✗ Error: ") + str(e),
			             cmd=self.settings_menu)
		self.add_dir(self._("« Back"), cmd=self.settings_menu)


	def action_clear_picon_404_cache(self):
		"""Clears the picon 404 negative cache.

		Useful when the user fixes broken channel icons in the TVH webUI and wants
		to download them again now without waiting for the 1h auto-expire.
		"""
		try:
			from ._picons import _picon_404_clear, _picon_404_count
			before = _picon_404_count()
			_picon_404_clear()
			self.add_dir(self._("✓ 404 picon cache cleared (was: %d entries)")
			             % before, cmd=self.settings_menu)
			self.add_dir(self._("Next picon refresh will retry all broken icons"),
			             cmd=self.settings_menu)
			# start the retry in the background right away
			try:
				self.tvh.init_picons_async()
				self.add_dir(self._("✓ Picon download retry triggered in background"),
				             cmd=self.settings_menu)
			except Exception:
				pass
		except Exception as e:
			self.add_dir(self._("✗ Error: ") + str(e),
			             cmd=self.settings_menu)
		self.add_dir(self._("« Back"), cmd=self.settings_menu)


	def action_tvh_picons_full_refresh(self):
		"""Full picon refresh: deletes the WHOLE set of TVH picons and downloads it again.

		Deleting only the picons whose service ref is in the CURRENT userbouquet
		isn't enough: when a channel was added in Tvheadend and the others shifted,
		the old picons belonged to refs no longer in the bouquet (or to refs that now
		belong to another channel) and a "refresh" left them on disk. Steps:
		    1. invalidate the channel cache (HTTP and HTSP metadata) - fresh list
		    2. delete the /tmp imagecache + the 404 cache
		    3. set _picon_wipe_pending -> after generating the bouquet refresh_bouquet
		          deletes ALL picons of this addon by TID/ONID/NS in the file name
		          (_wipe_tvh_picons) and _remap_picons_to_bouquet downloads the whole set
		          again under the names from the fresh bouquet.
		Picons of other addons / satellite stay untouched. Combined with the stable
		SIDs (_bouquet_sids.py) the picons have no reason to shift after this step.
		"""
		if not self._check_tvh_silent():
			self.add_dir(self._("✗ TVH login failed - check settings"),
			             cmd=self.settings_menu)
			return
		if self._bouquet_gen is None and TvheadendBouquetXmlEpgGenerator is not None:
			try:
				self._bouquet_gen = TvheadendBouquetXmlEpgGenerator(self)
			except Exception:
				self._bouquet_gen = None
		if self._bouquet_gen is None:
			self.add_dir(self._("✗ Bouquet generator not initialised"),
			             cmd=self.settings_menu)
			return
		if not self._bouquet_gen.get_setting('enable_userbouquet'):
			self.add_dir(self._("✗ Userbouquet export is disabled — enable it first"),
			             cmd=self.settings_menu)
			self.add_dir(self._("« Back"), cmd=self.settings_menu)
			return
		if not self._bouquet_gen.get_setting('enable_picons'):
			self.add_dir(self._("✗ Picon download is disabled — enable 'Automatically "
			                    "download picons' in Userbouquet settings"),
			             cmd=self.settings_menu)
			self.add_dir(self._("« Back"), cmd=self.settings_menu)
			return
		try:
			import threading as _threading

			def _bg_full_refresh():
				try:
					# 1) fresh channel list (HTSP metadata too)
					try:
						self.tvh.invalidate_channels_cache()
					except Exception:
						pass
					try:
						_invalidate_classify_cache(self.pstate.dvr_classify_cache)
					except Exception:
						pass

					# 2) internal /tmp cache + 404 cache
					try:
						cache_dir = self.tvh._img_cache_dir
						if os.path.isdir(cache_dir):
							for cf in os.listdir(cache_dir):
								if cf.startswith('imagecache_'):
									try:
										os.remove(os.path.join(cache_dir, cf))
									except Exception:
										pass
					except Exception:
						pass
					try:
						from ._picons import _picon_404_clear
						_picon_404_clear()
					except Exception:
						pass

					# 3) full wipe + regeneration + download
					self._bouquet_gen._picon_wipe_pending = True
					try:
						self.save_cached_data('bouquet', {})
					except Exception:
						pass
					try:
						self._bouquet_gen.load_channel_list()
					except Exception:
						pass
					self._bouquet_gen.refresh_bouquet()

					try:
						self.tvh.init_picons_async()
					except Exception:
						pass
					self.log_info('[Tvheadend.picons] full_refresh: done')
				except Exception as _e:
					try:
						self.log_error('[Tvheadend.picons] full_refresh failed: %s' % _e)
					except Exception:
						pass

			_t = _threading.Thread(target=_bg_full_refresh, name='TVHPiconFullRefresh')
			_t.daemon = True
			_t.start()

			self.add_dir(self._("✓ Full picon refresh started in background "
			                    "(deleting old TVH picons + re-downloading)"),
			             cmd=self.settings_menu)
			self.add_dir(self._("Progress: see /tmp/archivCZSK.log "
			                    "(filter '[Tvheadend.picons')"),
			             cmd=self.settings_menu)
		except Exception as e:
			self.add_dir(self._("✗ Error: ") + str(e),
			             cmd=self.settings_menu)
		self.add_dir(self._("« Back"), cmd=self.settings_menu)
