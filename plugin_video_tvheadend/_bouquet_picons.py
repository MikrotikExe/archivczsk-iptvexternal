# -*- coding: utf-8 -*-
"""
_bouquet_picons.py - picons for the userbouquet (/usr/share/enigma2/picon).

Design:

    * the ONLY picon download path for the bouquet is _remap_picons_to_bouquet.
        The framework BouquetGeneratorTemplate.download_picons (patched in
        bouquet.py) is a no-op - otherwise it ran in parallel with the remap,
        downloaded the same files a second time and did its own auth probe.
    * respects the "Automatically download picons" setting (enable_picons).
    * source index (data_path('picon_sources.json')): picon name -> icon URL in
        Tvheadend. When a channel's logo changes (another imagecache ID), the picon
        is downloaded again even if the file already exists.
    * _wipe_tvh_picons: deletes ALL picons belonging to this addon by the
        namespace in the service ref (TID/ONID/NS are unique for the addon), not only
        those of the current bouquet. Used by the "full refresh" action and once
        after stable SIDs were introduced (_bouquet_sids.py), when the picons on disk
        may be shifted against the channels.
    * downloads run in 4 threads.
"""
from __future__ import absolute_import, unicode_literals

import json
import os
import re
import threading

from ._paths import data_path

_PICON_DIRS = ('/usr/share/enigma2/picon', '/media/hdd/picon', '/media/usb/picon')
_PICON_SOURCES_FILE = 'picon_sources.json'
_PICON_WORKERS = 4


class BouquetPiconsMixin(object):
	"""Picon part of TvheadendBouquetXmlEpgGenerator. Depends on _log and get_setting
	(BouquetCommonMixin), get_bouquet_channels/load_channel_list (main class),
	self._channels, self.cp.tvh and self.tid/onid/namespace (framework
	BouquetXmlEpgGenerator.__init__) via MRO."""

	# ------------------------------------------------------------------
	# source index
	# ------------------------------------------------------------------
	def _picon_sources_path(self):
		return data_path(_PICON_SOURCES_FILE)

	def _picon_sources_load(self):
		try:
			with open(self._picon_sources_path(), 'r') as f:
				d = json.load(f)
			return d if isinstance(d, dict) else {}
		except Exception:
			return {}

	def _picon_sources_save(self, d):
		p = self._picon_sources_path()
		tmp = p + '.tmp'
		try:
			with open(tmp, 'w') as f:
				json.dump(d, f, sort_keys=True)
				f.flush()
				os.fsync(f.fileno())
			os.rename(tmp, p)
		except Exception as e:
			self._log("picon_sources: cannot write %s: %s" % (p, e))
			try:
				os.remove(tmp)
			except Exception:
				pass

	# ------------------------------------------------------------------
	# deletion
	# ------------------------------------------------------------------
	def _tvh_picon_name_re(self):
		"""Regex for this addon's picon files: <type>_0_<stype>_<SID>_<TID>_<ONID>_<NS>_0_0_0.png
		(the type may be 1 or a legacy 4097/5001/5002 from versions before the normalisation)."""
		try:
			tail = '_%X_%X_%X_0_0_0' % (int(self.tid), int(self.onid), int(self.namespace))
		except Exception:
			return None
		return re.compile(r'^\d+_0_[0-9a-f]+_[0-9a-f]+' + re.escape(tail) + r'\.png$', re.I)

	def _wipe_tvh_picons(self):
		"""Deletes all picons belonging to this addon (by TID/ONID/NS in the file
		name) from all picon directories + the source index. Picons of other
		addons / satellite stay. Returns the number of deleted files."""
		rx = self._tvh_picon_name_re()
		if rx is None:
			self._log("_wipe_tvh_picons: namespace unknown, nothing deleted")
			return 0
		deleted = 0
		for pdir in _PICON_DIRS:
			if not os.path.isdir(pdir):
				continue
			try:
				names = os.listdir(pdir)
			except Exception as e:
				self._log("_wipe_tvh_picons: cannot list %s: %s" % (pdir, e))
				continue
			for fn in names:
				if not rx.match(fn):
					continue
				try:
					os.remove(os.path.join(pdir, fn))
					deleted += 1
				except Exception:
					pass
		try:
			os.remove(self._picon_sources_path())
		except Exception:
			pass
		self._log("_wipe_tvh_picons: deleted %d TVH picon files (pattern %s)" % (deleted, rx.pattern))
		return deleted

	# ------------------------------------------------------------------
	# remap / download
	# ------------------------------------------------------------------
	def _remap_picons_to_bouquet(self):
		"""Downloads/stores the picons under a name that EXACTLY matches the service
		ref in the userbouquet.

		For every bouquet (TV + radio) we walk in parallel:
		    - #SERVICE lines of the file -> target picon names (service type
		        normalised to 1, that is how Enigma2 looks for them)
		    - get_bouquet_channels(ctype) -> icon_public_url of the channels
		Both are in identical order (the bouquet was generated from
		get_bouquet_channels), so the i-th non-separator line matches the i-th
		channel - even with multi-tag categories, where a channel repeats.

		An existing file is skipped ONLY when the source index says it was
		downloaded from the same icon. A logo change in Tvheadend (another imagecache
		ID) or a file without an index entry = download again.
		"""
		if not self.get_setting('enable_picons'):
			self._log("_remap_picons_to_bouquet: enable_picons=off, skipping")
			return

		picon_dir = _PICON_DIRS[0]
		if not os.path.isdir(picon_dir):
			try:
				os.makedirs(picon_dir)
			except Exception as e:
				self._log("_remap_picons_to_bouquet: cannot create picon dir: %s" % e)
				return

		if not self._channels:
			try:
				self.load_channel_list()
			except Exception:
				pass

		# only refs of this addon (fields 5-10 = TID_ONID_NS_0_0_0). With the XML
		# EPG disabled the framework writes REAL satellite refs for channels found
		# in lamedb - those must not be remapped, otherwise the TVH logo would
		# overwrite the user's real satellite picon.
		try:
			own_tail = '_%X_%X_%X_0_0_0' % (int(self.tid), int(self.onid), int(self.namespace))
		except Exception:
			own_tail = None

		icon_by_key = {}
		for ch in self._channels:
			icon = (ch.get('icon_public_url') or '').strip()
			for k in (ch.get('key'), ch.get('uuid')):
				if k:
					icon_by_key[k] = icon

		# pair the bouquet service refs with the channels for TV and radio.
		mapping = []  # (picon_name, icon_public_url)
		base = "/etc/enigma2"
		bouquet_files = [
			("userbouquet.tvheadend_tv.tv", "tv"),
			("userbouquet.tvheadend_radio.radio", "radio"),
			("userbouquet.tvheadend_radio.tv", "radio"),
		]

		for fn, ctype in bouquet_files:
			path = os.path.join(base, fn)
			if not os.path.isfile(path):
				continue

			# 1) service refs from the bouquet file (non-separators, in order)
			refs = []
			try:
				with open(path, 'r') as f:
					for line in f:
						if not line.startswith('#SERVICE'):
							continue
						parts = line.split(':')
						if len(parts) < 11:
							continue
						if parts[1] == '64' or 'FROM BOUQUET' in line:
							continue
						stype = parts[0].replace('#SERVICE', '').strip()
						ref10 = [stype] + parts[1:10]
						ref10[0] = '1'
						name = '_'.join(p.strip() for p in ref10)
						if own_tail is not None and not name.upper().endswith(own_tail.upper()):
							name = None   # foreign (lamedb) ref - keep the position, don't download
						refs.append(name)
			except Exception as e:
				self._log("_remap_picons_to_bouquet: read %s failed: %s" % (fn, e))
				continue

			# 2) icon_public_url from get_bouquet_channels (non-separators, in order)
			icons = []
			try:
				for item in self.get_bouquet_channels(ctype):
					if item.get('is_separator'):
						continue
					icons.append(icon_by_key.get(item.get('key'), ''))
			except Exception as e:
				self._log("_remap_picons_to_bouquet: get_bouquet_channels(%s) failed: %s" % (ctype, e))
				continue

			# 3) pair the i-th ref with the i-th icon (identical order)
			if len(refs) != len(icons):
				self._log("_remap_picons_to_bouquet: %s ref/icon mismatch (refs=%d, icons=%d)" % (fn, len(refs), len(icons)))
			paired = 0
			foreign = 0
			for i in range(min(len(refs), len(icons))):
				if refs[i] is None:
					foreign += 1
					continue
				if icons[i]:
					mapping.append((refs[i], icons[i]))
					paired += 1
			if foreign:
				self._log("_remap_picons_to_bouquet: %s skipped %d lamedb/foreign refs" % (fn, foreign))
			self._log("_remap_picons_to_bouquet: %s paired %d channels" % (fn, paired))

		if not mapping:
			self._log("_remap_picons_to_bouquet: nothing to map")
			return

		try:
			import requests as _req
		except ImportError:
			self._log("_remap_picons_to_bouquet: requests missing")
			return

		tvh = self.cp.tvh

		def http_url_fn(icon):
			# URL WITHOUT inline credentials - the auth goes via the session (below),
			# like all other requests of the addon (respects http_auth_mode
			# basic/digest/none and SHA-256 digest). requests ignores inline
			# user:password in the URL and percent-encoding the password would
			# break the digest.
			if not icon:
				return None
			if icon.startswith(('http://', 'https://')):
				return icon
			if icon.startswith(('file://', 'picon://')):
				return None
			return tvh._url(icon)

		sess = _req.Session()
		try:
			tvh._apply_auth_to_session(sess)
		except Exception as e:
			self._log("_remap_picons_to_bouquet: auth setup failed: %s" % e)

		sources = self._picon_sources_load()
		jobs = []
		skipped = 0
		seen = set()
		for ref_name, icon in mapping:
			if ref_name in seen:
				continue
			seen.add(ref_name)
			dst = os.path.join(picon_dir, ref_name + '.png')
			try:
				exists = os.path.isfile(dst) and os.path.getsize(dst) > 0
			except Exception:
				exists = False
			if exists and sources.get(ref_name) == icon:
				skipped += 1
				continue
			try:
				http_url = http_url_fn(icon)
			except Exception:
				http_url = None
			if not http_url:
				continue
			jobs.append((ref_name, icon, http_url, dst, exists))

		stats = {'written': 0, 'failed': 0, 'replaced': 0}
		lock = threading.Lock()

		def _fetch(job):
			ref_name, icon, http_url, dst, exists = job
			try:
				r = sess.get(http_url, timeout=10)
				if r.status_code == 200 and r.content and len(r.content) > 100:
					tmp = dst + '.tmp'
					with open(tmp, 'wb') as f:
						f.write(r.content)
					os.rename(tmp, dst)
					with lock:
						stats['written'] += 1
						if exists:
							stats['replaced'] += 1
						sources[ref_name] = icon
					return
			except Exception:
				pass
			with lock:
				stats['failed'] += 1

		if jobs:
			idx = {'i': 0}

			def _worker():
				while True:
					with lock:
						if idx['i'] >= len(jobs):
							return
						job = jobs[idx['i']]
						idx['i'] += 1
					_fetch(job)

			threads = []
			for _ in range(min(_PICON_WORKERS, len(jobs))):
				t = threading.Thread(target=_worker)
				t.daemon = True
				t.start()
				threads.append(t)
			for t in threads:
				t.join()

		# drop names that are no longer in the bouquet from the index
		for k in list(sources.keys()):
			if k not in seen:
				sources.pop(k, None)
		self._picon_sources_save(sources)

		self._log("_remap_picons_to_bouquet: done (written=%d, replaced=%d, skipped=%d, "
		          "failed=%d, total_mapped=%d)"
		          % (stats['written'], stats['replaced'], skipped, stats['failed'], len(seen)))
