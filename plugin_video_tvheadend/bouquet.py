# -*- coding: utf-8 -*-

import hashlib
import re
import time

from tools_archivczsk.generator.bouquet_xmlepg import BouquetXmlEpgGenerator, BouquetGenerator
# the framework calls download_picons via the parent class
# (BouquetGeneratorTemplate.download_picons), not via the child (BouquetGenerator),
# so the patch must be applied to the parent.
from tools_archivczsk.generator.bouquet import BouquetGeneratorTemplate

from tools_archivczsk.string_utils import strip_accents

from ._bouquet_common import BouquetCommonMixin
from ._bouquet_tags import BouquetTagsMixin
from ._bouquet_radio import BouquetRadioMixin
from ._bouquet_dvb import BouquetDvbMixin
from ._bouquet_picons import BouquetPiconsMixin
from ._bouquet_sids import StableSidMap


# Masking of credentials in URLs before writing to the log. Used wherever
# a URL in the form scheme://user:password@host/path could get into
# archivCZSK.log.
_CREDS_IN_URL = re.compile(r'(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*://)[^/@\s]+@')


def _mask_credentials(url):
	"""Replaces user:password in a URL with ***. Non-URL values are returned unchanged."""
	if not url:
		return url
	try:
		return _CREDS_IN_URL.sub(lambda m: m.group('scheme') + '***@', str(url))
	except Exception:
		return '***'


# The framework BouquetGeneratorTemplate.download_picons() calls
# s.get(url) with a URL in the form http://user:pass@host/path - Python requests
# IGNORES inline credentials (CVE-2023-32681) -> 401 for everything. That's why
# the framework download_picons is monkey-patched.
#
# The patch is a NO-OP: a separate download loop in the framework thread ran
# IN PARALLEL with _remap_picons_to_bouquet (see _bouquet_picons.py) and both
# downloaded the same files. The only path is _remap_picons_to_bouquet: it has
# the exact names from the userbouquet, a source index (logo change = download
# again) and runs only after the generation finished, when the files are on disk.
def _install_picon_download_patch(cp):
	"""Monkey-patches the framework BouquetGeneratorTemplate.download_picons to a no-op
	(idempotent, once per session). Picons are downloaded by _remap_picons_to_bouquet."""
	BGT = BouquetGeneratorTemplate
	if getattr(BGT, '_tvh_dp_patched', False):
		return

	_cp_ref = cp

	def _patched_dp(picons):
		try:
			_cp_ref.log_debug('[Tvheadend.picons] framework download_picons (%d) '
			                  'skipped — handled by _remap_picons_to_bouquet'
			                  % (len(picons) if picons else 0))
		except Exception:
			pass

	BGT.download_picons = staticmethod(_patched_dp)
	BGT._tvh_dp_patched = True


class _TvhBouquetGenerator(BouquetGenerator):
	"""
	Thin override of the framework BouquetGenerator - applies the user-overridden
	bouquet display name from the plugin settings (userbouquet_custom_name_tv /
	userbouquet_custom_name_radio). All common init logic (prefix,
	profile suffix, namespace, TID, ONID, etc.) is inherited from the framework parent.
	"""

	def __init__(self, bxeg, channel_type=None):
		# The framework parent creates the prefix, default name, namespace, TID, etc.
		BouquetGenerator.__init__(self, bxeg, channel_type)

		# player_name="3" (or legacy "4") = "DVB (OE>=2.5)".
		# The framework doesn't know our DVB index reliably (its 3=DMM/8193), so
		# for the generation it gets the safe exteplayer3 base (5002) - this creates
		# clean lines with proxy URLs. The real rewrite to type 1 + direct
		# TVH URL is done by refresh_bouquet -> _rewrite_bouquets_to_dvb (triggered
		# by the saved player_name=3/4 value, not by this local one).
		if str(self.player_name) in ('3', '4'):
			try:
				bxeg.cp.log_info('[Tvheadend.bouquet] player_name="%s" (DVB) - '
				                 'framework base = exteplayer3, refs will be rewritten '
				                 'to native DVB (type 1 + direct URL)'
				                 % self.player_name)
			except Exception:
				pass
			self.player_name = '2'

		# install the picon download patch (idempotent, runs once)
		try:
			_install_picon_download_patch(bxeg.cp)
		except Exception as _e:
			try:
				bxeg.cp.log_error('[Tvheadend.picons] patch install failed: %s' % _e)
			except Exception:
				pass

		# Custom name override from the user settings - replaces the framework default
		# "bxeg.name + ' ' + channel_type" when set.
		try:
			if channel_type == 'radio':
				custom = (bxeg.get_setting('userbouquet_custom_name_radio') or '').strip()
			else:
				custom = (bxeg.get_setting('userbouquet_custom_name_tv') or '').strip()
		except Exception:
			custom = ''

		if custom:
			# Keep the profile suffix the framework appended via
			# bxeg.get_profile_info() - for multi-profile setups.
			profile_info = None
			try:
				profile_info = bxeg.get_profile_info()
			except Exception:
				pass
			if profile_info is not None:
				self.name = custom + ' - ' + profile_info[1]
			else:
				self.name = custom


class TvheadendBouquetXmlEpgGenerator(BouquetCommonMixin, BouquetTagsMixin, BouquetRadioMixin, BouquetDvbMixin, BouquetPiconsMixin, BouquetXmlEpgGenerator):
	"""
	Tvheadend -> ArchivCZSK bouquet + xmlepg + enigmaepg generator
	"""

	def __init__(self, content_provider):
		self.cp = content_provider

		self.bouquet_settings_names = (
			'enable_userbouquet',
			'enable_userbouquet_radio',
			'userbouquet_categories',

			# custom bouquet display names
			'userbouquet_custom_name_tv',
			'userbouquet_custom_name_radio',

			'enable_xmlepg',
			'xmlepg_days',

			'enable_picons',
			'player_name',
			'bouquet_refresh_interval',
		)

		# support TV + RADIO
		BouquetXmlEpgGenerator.__init__(self, content_provider, channel_types=('tv', 'radio'))

		# override the bouquet generator - minimal subclass over the framework
		# default (see _TvhBouquetGenerator), applies only the custom display name
		self.bouquet_generator = _TvhBouquetGenerator

		self._channels = []
		self._key_to_url = {}
		# Persistent channel -> SID map (see _bouquet_sids.py).
		# Created here (not lazily), because load_channel_list runs from two
		# threads at once and two simultaneous initialisations would create two maps.
		try:
			self._sid_map = StableSidMap(log=self._log)
		except Exception as e:
			self._sid_map = None
			try:
				self.cp.log_error('[Tvheadend.bouquet] StableSidMap init failed: %s' % e)
			except Exception:
				pass
		# True = before the next bouquet generation delete all TVH
		# picons and download them again (once after introducing stable
		# SIDs, or on request of the "full picon refresh" action).
		self._picon_wipe_pending = False
		self._epg_cache = None
		self._epg_cache_ts = 0  # TTL stamp for _epg_cache
		self._tagmap = None

		# TAG ORDER CACHE (sorting categories according to TVH "index")
		self._taguuid_to_order = None        # uuid -> index
		self._tagnorm_to_order = None        # normalized-name -> index

	# -------------------------------------------------
	# logging helper
	# -------------------------------------------------


	# -------------------------------------------------
	# Settings helpers
	# -------------------------------------------------




	# -------------------------------------------------

	def logged_in(self):
		return True

	# -------------------------------------------------
	# TVH TAGS -> RADIO DETECT (+ categories)
	# -------------------------------------------------







	# -------------------------------------------------
	# CHANNELS
	# -------------------------------------------------

	def get_channels_checksum(self, channel_type):
		if channel_type not in ('tv', 'radio'):
			return '0'

		if not self._channels:
			self.load_channel_list()

		want_radio = (channel_type == 'radio')

		h = hashlib.md5()
		for ch in self._channels:
			if bool(ch.get('is_radio')) != want_radio:
				continue
			s = "%s|%s|%s|%s|%s" % (
				ch.get('uuid', ''),
				ch.get('name', ''),
				ch.get('id', 0),
				ch.get('icon_public_url') or '',
				'R' if ch.get('is_radio') else 'T'
			)
			h.update(s.encode('utf-8', errors='ignore'))
		return h.hexdigest()

	def load_channel_list(self):
		# Don't modify self._channels on the fly. Build a local list and
		# assign it atomically at the end. When two refresh threads ran at once
		# (auto-refresh + manual, or a double click), one reset
		# self._channels=[] while the other appended -> channels got duplicated.
		# The local build + dedup by uuid solves it: the result is always unique
		# regardless of the number of concurrent calls.
		self._epg_cache = None
		self._epg_cache_ts = 0   # reset the TTL stamp on channel reload
		self._tagmap = None

		# reset tag-order cache
		self._taguuid_to_order = None
		self._tagnorm_to_order = None

		try:
			channels = self.cp.tvh.get_channels() or []
		except Exception:
			channels = []

		channels = [c for c in channels if c.get('enabled', True)]

		def _num(x):
			try:
				return int(x.get('number') or 0)
			except Exception:
				return 0

		channels = sorted(channels, key=_num)

		# Stable SIDs. The channel number is NOT the channel 'id' (=SID) anymore;
		# it only sorts the bouquet. The SID is assigned once and stays with
		# the channel (by its uuid) even after renumbering/adding channels,
		# so the picon files 1_0_1_<SID>_... stay correctly assigned.
		sid_map = self._sid_map
		seeding_now = bool(sid_map is not None and sid_map.seeded)

		local_channels = []
		local_key_to_url = {}
		seen_uuids = set()
		fallback_id = 10000
		for ch in channels:
			uuid = ch.get('uuid') or ''
			if not uuid:
				continue
			# DEDUP: skip when the same uuid was already processed (protection against
			# duplicates from the TVH API or repeated processing)
			if uuid in seen_uuids:
				continue
			seen_uuids.add(uuid)

			name = ch.get('name') or uuid
			number = _num(ch)

			service_uuid = ''
			try:
				services = ch.get('services') or []
				if services:
					service_uuid = services[0]
			except Exception:
				service_uuid = ''

			try:
				url = self.cp.tvh.make_live_stream_url(
					channel_uuid=uuid,
					service_uuid=(service_uuid or None)
				)
			except Exception:
				continue

			icon_public_url = (ch.get('icon_public_url') or '').strip()

			try:
				is_radio = self._is_radio_by_tags(ch.get('tags') or [])
			except Exception:
				is_radio = False

			ch_id = number if number > 0 else fallback_id
			if number <= 0:
				fallback_id += 1
			if sid_map is not None:
				try:
					stable = sid_map.get(uuid, seed_id=ch_id)
					if stable:
						ch_id = stable
				except Exception as e:
					self._log("load_channel_list: sid_map.get(%s) failed: %s" % (uuid, e))

			item = {
				'uuid': uuid,
				'name': name,
				'id': int(ch_id),
				'key': uuid,
				'adult': False,
				# picon: URL instead of None. Channels without icon_public_url get
				# None from make_icon_http_url - the picon is skipped.
				'picon': self.cp.tvh.make_icon_http_url(icon_public_url),
				'icon_public_url': icon_public_url,
				'is_radio': bool(is_radio),
				'tags': ch.get('tags') or [],
			}

			local_channels.append(item)
			local_key_to_url[uuid] = url

		# Atomic assignment - only now, when the local list is complete.
		self._channels = local_channels
		self._key_to_url = local_key_to_url

		if sid_map is not None:
			try:
				saved = sid_map.save()
			except Exception:
				saved = False
			# One-time full picon reset ONLY when the map is safely on disk.
			# If it wasn't saved (full flash, read-only data dir), every start
			# would "seed" again and delete the picons again - we don't want that.
			if seeding_now:
				if saved:
					self._picon_wipe_pending = True
					self._log("load_channel_list: SID map created (%d channels) - "
					          "picons will be downloaded again once" % len(sid_map))
				else:
					try:
						self.cp.log_error('[Tvheadend.bouquet] failed to save the SID map '
						                  'to %s - stable SIDs will not work, '
						                  'check free space/permissions' % sid_map.path)
					except Exception:
						pass

		# debug: how many channels ended up with a picon URL set
		try:
			with_picon = sum(1 for c in self._channels if c.get('picon'))
			without_picon = len(self._channels) - with_picon
			sample = next((c['picon'] for c in self._channels if c.get('picon')), None)
			# The picon URL contains inline credentials
			# (http://user:password@host/...). This line was written to the log on
			# every load_channel_list, so anyone who attached archivCZSK.log to a bug
			# report would publish the TVH server user name and password. Masked.
			self._log("load_channel_list: %d channels total, %d with picon URL, %d without. "
			          "Sample picon URL: %r" % (len(self._channels), with_picon,
			                                     without_picon,
			                                     _mask_credentials(sample)))
		except Exception:
			pass

		return True

	def get_url_by_channel_key(self, channel_key):
		return self._key_to_url.get(channel_key, '')

	def get_bouquet_channels(self, channel_type=None):
		if not self._channels:
			self.load_channel_list()

		want_radio = (channel_type == 'radio')
		use_categories = self.get_setting("userbouquet_categories")

		# FIX: if separate radio bouquet is enabled, TV bouquet must not contain radio channels
		separate_radio = self.get_setting("enable_userbouquet_radio")

		if not use_categories:
			for ch in self._channels:
				if (channel_type == 'tv') and separate_radio and bool(ch.get('is_radio')):
					continue

				if bool(ch.get('is_radio')) != want_radio:
					continue
				yield {
					'name': ch['name'],
					'id': ch['id'],
					'key': ch['key'],
					'adult': False,
					'picon': ch.get('picon'),
					'is_separator': False,
				}
			return

		categories = {}
		for ch in self._channels:
			if (channel_type == 'tv') and separate_radio and bool(ch.get('is_radio')):
				continue

			if bool(ch.get('is_radio')) != want_radio:
				continue

			cats = self._get_channel_categories(ch)
			if not cats:
				cats = ["Ostatné"]

			for c in cats:
				categories.setdefault(c, []).append(ch)

		for cat in sorted(
			categories.keys(),
			key=lambda x: (
				self._category_order(x),
				strip_accents(x).lower() if x else ''
			)
		):
			yield {
				'name': "--- %s ---" % cat,
				'is_separator': True,
			}
			for ch in categories[cat]:
				yield {
					'name': ch['name'],
					'id': ch['id'],
					'key': ch['key'],
					'adult': False,
					'picon': ch.get('picon'),
					'is_separator': False,
				}

	def get_xmlepg_channels(self):
		if not self._channels:
			self.load_channel_list()

		for ch in self._channels:
			id_content = (ch['uuid'] or '').replace('-', '_')
			yield {
				'name': ch['name'],
				'id': ch['id'],
				'id_content': id_content,
				'key': ch['uuid'],
			}








	# Framework EPG injection: BouquetXmlEpgGenerator.refresh_xmlepg()
	# automatically calls EnigmaEpgGenerator.run() -> iterates over
	# get_xmlepg_channels() + get_epg() -> eEPGCache.importEvent().

	def refresh_bouquet(self, *args, **kwargs):
		# Override of the framework `refresh_bouquet()`.
		# This is the key hook called on:
		#   1. plugin init (after the dependency resolve finished)
		#   2. settings_changed -> bouquet_settings_changed -> __bouquet_refreshed
		#      (i.e. when the user toggles `enable_userbouquet` or
		#      `enable_userbouquet_radio` in the UI)
		#   3. periodic refresh via `bouquet_refresh_interval`
		#
		# After the parent refresh_bouquet finishes, _fix_radio_bouquet_filenames
		# is called synchronously (the framework method is synchronous, so when it
		# returns, the userbouquet files are already on disk).
		# When `enable_userbouquet` is turned off, the framework
		# calls `userbouquet_remove()`, which looks for `userbouquet.<prefix>.tv`.
		# _fix_radio_bouquet_filenames renamed it to
		# `userbouquet.tvheadend_radio.radio`, so the framework doesn't find it
		# and `Tvheadend Radio` would stay in `bouquets.radio`. Orphaned
		# `.radio` files are cleaned up here after the parent call when the setting is off.
		enabled_before = bool(self.get_setting('enable_userbouquet'))

		self._log("refresh_bouquet: starting (framework hook, enabled=%s)" % enabled_before)
		try:
			ret = BouquetXmlEpgGenerator.refresh_bouquet(self, *args, **kwargs)
		except Exception as e:
			self._log("refresh_bouquet: parent call failed: %s" % e)
			ret = None

		if enabled_before:
			# One-time full picon reset - after introducing
			# stable SIDs (the map was just created) or on request of the action
			# "Force re-download all TVH picons". Deleted only HERE (after the parent
			# call), because load_channel_list, which sets the flag, runs
			# inside the parent refresh_bouquet. _remap below then downloads everything.
			if self._picon_wipe_pending and self.get_setting('enable_picons'):
				self._picon_wipe_pending = False
				try:
					self._wipe_tvh_picons()
				except Exception as e:
					self._log("refresh_bouquet: _wipe_tvh_picons raised: %s" % e)

			# Enable path: rename .tv -> .radio + move the references
			try:
				self._fix_radio_bouquet_filenames()
			except Exception as e:
				self._log("refresh_bouquet: _fix_radio_bouquet_filenames raised: %s" % e)

			# when the "DVB (OE>=2.5)" player is selected (player_name=3,
			# or legacy 4), rewrite the service refs (type 1 + direct TVH URL)
			# BEFORE the picon remap, so the picon names (1_0_1_...) match.
			try:
				if str(self.get_setting('player_name')) in ('3', '4'):
					self._rewrite_bouquets_to_dvb()
			except Exception as e:
				self._log("refresh_bouquet: _rewrite_bouquets_to_dvb raised: %s" % e)

			# Remap the picons to the bouquet service refs. The framework
			# stores the picon files with a name derived from its internal SID
			# pairing (e.g. 5002_0_1_100_...), which does NOT match the service
			# ref in the userbouquet (1_0_1_2_...), so Enigma2 didn't show the
			# picons. This method downloads/renames the picons to the exact
			# name = service ref from the userbouquet.
			try:
				self._remap_picons_to_bouquet()
			except Exception as e:
				self._log("refresh_bouquet: _remap_picons_to_bouquet raised: %s" % e)
		else:
			# Disable path: the framework can't delete .radio files (looks for .tv).
			# Clean up orphaned tvheadend .radio files + their references
			# in bouquets.radio.
			try:
				self._cleanup_orphaned_radio_bouquets()
			except Exception as e:
				self._log("refresh_bouquet: _cleanup_orphaned_radio_bouquets raised: %s" % e)

		# Reload the Enigma2 bouquet cache so the UI reflects the rename
		# (.tv -> .radio) and the move of references between bouquets.tv / .radio
		# right away. A FULL reload (reloadServicelist + OpenWebif
		# servicelistreload), not only reloadBouquets - without reloadServicelist
		# Enigma2 keeps the old picons in memory until a GUI restart.
		try:
			from enigma import eDVBDB
			db = eDVBDB.getInstance()
			db.reloadBouquets()
			self._log("refresh_bouquet: eDVBDB.reloadBouquets() OK")
			# KEY: reloadServicelist forces Enigma2 to reload the
			# service list including the picon assignment (without a GUI restart).
			try:
				db.reloadServicelist()
				self._log("refresh_bouquet: eDVBDB.reloadServicelist() OK")
			except Exception as _e:
				self._log("refresh_bouquet: reloadServicelist failed: %s" % _e)
		except ImportError:
			pass
		except Exception as e:
			self._log("refresh_bouquet: eDVBDB reload failed: %s" % e)

		# OpenWebif servicelistreload - an additional trigger that also clears
		# the skin picon cache.
		try:
			try:
				from urllib.request import urlopen as _urlopen
			except ImportError:
				from urllib2 import urlopen as _urlopen
			resp = _urlopen('http://127.0.0.1/web/servicelistreload?mode=2',
			                timeout=5)
			try:
				resp.read()
			finally:
				try:
					resp.close()
				except Exception:
					pass
			self._log("refresh_bouquet: OpenWebif servicelistreload OK")
		except Exception:
			# OpenWebif doesn't have to be running - that's fine
			pass

		return ret



	# -------------------------------------------------
	# FAST EPG
	# -------------------------------------------------


	# TTL for the EPG cache, so a 24/7 box doesn't keep the EPG
	# from the E2 start day forever.
	_EPG_CACHE_TTL_SEC = 1800  # 30 min

	def get_epg(self, channel, fromts, tots):
		ch_uuid = channel.get('key') or ''
		if not ch_uuid:
			return

		fromts_i = int(fromts)
		tots_i = int(tots)

		# TTL check for _epg_cache
		now_ts = int(time.time())
		cache_ts = getattr(self, '_epg_cache_ts', 0)
		if (self._epg_cache is not None and cache_ts > 0
		        and (now_ts - cache_ts) >= self._EPG_CACHE_TTL_SEC):
			self._epg_cache = None
			try:
				self._log("EPG cache expired (age %ds > TTL %ds), reloading" %
				          (now_ts - cache_ts, self._EPG_CACHE_TTL_SEC))
			except Exception:
				pass

		# The cache is built into a LOCAL dict and assigned only
		# when finished. get_epg() is a generator called by the framework for
		# EVERY channel during the EPG export; meanwhile another thread
		# (load_channel_list during a bouquet refresh) may set
		# self._epg_cache = None.
		cache = self._epg_cache
		if cache is None:
			cache = {}
			if getattr(self.cp.tvh, 'is_htsp_mode', lambda: False)():
				# HTSP mode: EPG from the HTSP metadata (channelUuid = str(channelId))
				try:
					data = self.cp.tvh.htsp_fetch_metadata(with_epg=True) or {}
					for ev in data.get('events', []):
						cid = ev.get('channelId')
						if cid is None:
							continue
						start = int(ev.get('start') or 0)
						stop = int(ev.get('stop') or 0)
						if not start or not stop:
							continue
						if stop <= fromts_i or start >= tots_i:
							continue
						cache.setdefault(str(cid), []).append({
							'start': start, 'stop': stop,
							'title': ev.get('title') or '',
							'description': ev.get('description') or ev.get('summary') or '',
						})
				except Exception:
					pass
			else:
				try:
					data = self.cp.tvh.api_get(
						"api/epg/events/grid",
						{"limit": 999999, "sort": "start", "dir": "ASC"}
					) or {}
					entries = data.get("entries") or []
				except Exception:
					entries = []

				for ev in entries:
					try:
						cuuid = ev.get("channelUuid")
						if not cuuid:
							continue
						start = int(ev.get("start") or 0)
						stop = int(ev.get("stop") or 0)
						if not start or not stop:
							continue
						if stop <= fromts_i or start >= tots_i:
							continue
						cache.setdefault(cuuid, []).append(ev)
					except Exception:
						continue

			# atomic assignment only after it's finished
			self._epg_cache = cache
			self._epg_cache_ts = now_ts

		for ev in cache.get(ch_uuid, []):
			try:
				start = int(ev.get("start") or 0)
				stop = int(ev.get("stop") or 0)

				title = (self._pick(ev.get("title")) or '').strip()
				desc = (self._pick(ev.get("description")) or self._pick(ev.get("summary")) or '').strip()

				if not title:
					continue

				yield {"start": start, "end": stop, "title": title, "desc": desc}
			except Exception:
				continue
