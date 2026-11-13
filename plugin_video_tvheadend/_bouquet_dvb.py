# -*- coding: utf-8 -*-
import os
import re


class BouquetDvbMixin(object):
	"""DVB service-ref rewrite of the bouquets for TvheadendBouquetXmlEpgGenerator.
	The picon remap lives in _bouquet_picons.py (BouquetPiconsMixin).
	Depends on _read_lines/_write_lines/_log (BouquetCommonMixin) and the hook
	get_bouquet_channels (main class) via MRO; uses self._key_to_url."""

	def _rewrite_bouquets_to_dvb(self):
		"""
		Rewrites the generated userbouquet files to the native DVB player.

		The framework writes every channel as:
		    #SERVICE 5002:0:1:SID:TSID:ONID:NS:0:0:0:<Playlive proxy URL>:NAME
		Native DVB needs:
		    #SERVICE 1:0:1:SID:TSID:ONID:NS:0:0:0:<direct TVH URL>:NAME

		ONLY two things change: the type (field 0 -> '1') and the URL (field 10 -> direct
		TVH URL, profile pass, ':' escaped to '%3a'). Fields 1-9 (SID/TSID/NS) and the
		name stay untouched -> picon and EPG matching is preserved.

		The channel->URL mapping is POSITIONAL: the order of the non-separator lines in
		the file matches the order of get_bouquet_channels(channel_type). This avoids
		decoding the framework's Playlive key.

		CAUTION: the native DVB http source does BASIC auth. The server must allow
		plain/basic ("Both plain and digest"), otherwise the DVB chain fails to authenticate.
		"""
		base = "/etc/enigma2"
		# only the bouquets of this configuration profile - another profile has
		# another server and rewrites its own files
		own_files = dict(self._own_bouquet_files())
		try:
			files = [f for f in os.listdir(base) if f in own_files]
		except Exception as e:
			self._log("_rewrite_bouquets_to_dvb: cannot list %s: %s" % (base, e))
			return

		self._log("_rewrite_bouquets_to_dvb: BASIC auth required on TVH server "
		          "(Authentication type = Both/Plain), files=%r" % files)

		total = 0
		for fn in files:
			channel_type = own_files[fn]
			path = os.path.join(base, fn)

			# direct URLs in order (non-separator channels), profile pass.
			urls = []
			try:
				for ch in self.get_bouquet_channels(channel_type):
					if ch.get('is_separator'):
						continue
					urls.append(self._dvb_url_for_key(ch.get('key')))
			except Exception as e:
				self._log("_rewrite_bouquets_to_dvb: get_bouquet_channels(%s) "
				          "failed: %s" % (channel_type, e))
				continue

			lines = self._read_lines(path)
			if not lines:
				continue

			out = []
			idx = 0
			rewritten = 0
			for line in lines:
				if not line.startswith('#SERVICE '):
					out.append(line)
					continue
				ref = line[len('#SERVICE '):]
				parts = ref.split(':')
				# marker (1:64:...) or FROM BOUQUET -> leave as is
				if 'FROM BOUQUET' in line or (len(parts) > 1 and parts[1] == '64'):
					out.append(line)
					continue
				# channel line
				url_enc = urls[idx] if idx < len(urls) else ''
				idx += 1
				if not url_enc or len(parts) < 11:
					out.append(line)   # without a URL keep the original (type + proxy)
					continue
				parts[0] = '1'          # eServiceFactoryDVB
				parts[10] = url_enc     # direct TVH URL
				out.append('#SERVICE ' + ':'.join(parts))
				rewritten += 1

			if idx != len(urls):
				self._log("_rewrite_bouquets_to_dvb: %s count mismatch "
				          "(lines=%d, channels=%d) - some channels not rewritten"
				          % (fn, idx, len(urls)))

			if rewritten and self._write_lines(path, out):
				total += rewritten
				self._log("_rewrite_bouquets_to_dvb: %s -> %d DVB refs" % (fn, rewritten))

		self._log("_rewrite_bouquets_to_dvb: done, %d refs total" % total)

	def _dvb_url_for_key(self, channel_key):
		"""Direct TVH URL for the channel: profile forced to pass, ':' -> '%3a'."""
		url = self._key_to_url.get(channel_key, '') if channel_key else ''
		if not url:
			return ''
		# force the pass profile (verified for the native demux; transcode profiles
		# may cause PID/timing problems on the HW demux).
		if 'profile=' in url:
			url = re.sub(r'profile=[^&]*', 'profile=pass', url)
		else:
			url = url + ('&' if '?' in url else '?') + 'profile=pass'
		return url.replace(':', '%3a')
