# -*- coding: utf-8 -*-
"""
M3UProvider - external M3U + XMLTV source for Tvheadend plugin.

Fetches an M3U playlist from a URL, parses #EXTINF tags into channel
records, optionally fetches an XMLTV EPG to determine which channels
have EPG coverage, and exposes channel data for the bouquet writer.

Python 2.7 + Python 3.x compatible.
"""

from __future__ import absolute_import, unicode_literals, print_function

import re
import io
import time
import gzip

try:
	import lzma  # Py3
except ImportError:
	try:
		from backports import lzma
	except ImportError:
		lzma = None

# urllib for Py2/Py3
try:
	from urllib.request import Request, urlopen
	from urllib.parse import urlparse, parse_qs, urlunparse
except ImportError:
	from urllib2 import Request, urlopen
	from urlparse import urlparse, parse_qs, urlunparse


# -------------------------------------------------
# Regex helpers for M3U parsing
# -------------------------------------------------
_EXTINF_ATTR_RE = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')
# the line is no longer split at the first comma of the whole line (it broke
# attributes with a comma in the value, e.g. group-title="Kids, Family") - the
# regex takes only the `#EXTINF:<length>` header and the rest; see split_extinf().
_EXTINF_HEAD_RE = re.compile(r'^#EXTINF:\s*-?\d*(?:\.\d+)?\s*(.*)$')

# Default HTTP User-Agent (some IPTV providers reject default urllib UA)
_DEFAULT_UA = 'Mozilla/5.0 (Enigma2; Tvheadend-plugin) M3UProvider/1.0'

# query parameters whose value is masked in the logs
_SECRET_QUERY_KEYS = ('auth', 'ticket', 'token', 'password', 'pass', 'pwd')
_SECRET_QUERY_RE = re.compile(
	r'(?i)\b(' + '|'.join(_SECRET_QUERY_KEYS) + r')=([^&#\s]*)')


def mask_url(url):
	"""Returns a URL safe for the log: the values of auth=/ticket=/token= (and the
	like) in the query are replaced by '***' and the userinfo `user:pass@` by `***@`.
	Never raises - on error returns '<url>'."""
	if not url:
		return ''
	try:
		u = url if isinstance(url, (str, type(u''))) else str(url)
	except Exception:
		return '<url>'
	try:
		p = urlparse(u)
		netloc = p.netloc or ''
		if '@' in netloc:
			netloc = '***@' + netloc.rsplit('@', 1)[1]
		u = urlunparse((p.scheme, netloc, p.path, p.params, p.query, p.fragment))
	except Exception:
		pass
	try:
		u = _SECRET_QUERY_RE.sub(lambda m: m.group(1) + '=***', u)
	except Exception:
		return '<url>'
	return u


def split_extinf(line):
	"""Splits an #EXTINF line into (attrs dict, display_name).

	The attributes (key="value") are first taken by a regex from the whole line
	and REMOVED from the rest; the name is then the text after the first comma
	(commas inside attribute values are no longer in the rest, commas in the name
	itself stay). Handles
	`#EXTINF:-1 tvg-name="News, Sport" group-title="Kids, Family",Channel One`.
	Returns (None, None) when the line is not #EXTINF."""
	m = _EXTINF_HEAD_RE.match(line)
	if not m:
		return None, None
	rest = m.group(1) or ''
	attrs = dict(_EXTINF_ATTR_RE.findall(rest))
	stripped = _EXTINF_ATTR_RE.sub('', rest)
	if ',' in stripped:
		name = stripped.split(',', 1)[1]
	else:
		# no comma: some generators leave it out - name = the rest
		name = stripped
	return attrs, name.strip()


def _strip_bom(s):
	if s and s[:1] == '\ufeff':
		return s[1:]
	return s


def _decode_bytes(b):
	"""Best-effort decode of HTTP body bytes -> text (unicode on py2, str on py3)."""
	# `str` is the byte string on py2 - the check must be for bytes, otherwise the
	# playlist stayed undecoded there (a BOM wasn't stripped and a playlist that
	# isn't UTF-8 failed later in the parser)
	if not isinstance(b, bytes):
		return b
	# cp1250 before latin-1: playlists that are not UTF-8 are usually CZ/SK ones
	for enc in ('utf-8', 'cp1250', 'latin-1'):
		try:
			return b.decode(enc)
		except Exception:
			continue
	return b.decode('utf-8', 'replace')


def _maybe_decompress(data, url=''):
	"""Detect gzip/xz/plain XML by magic bytes; return raw XML bytes."""
	if not data:
		return data
	if data[:2] == b'\x1f\x8b':
		return gzip.decompress(data) if hasattr(gzip, 'decompress') \
			else gzip.GzipFile(fileobj=io.BytesIO(data)).read()
	if data[:6] == b'\xfd7zXZ\x00':
		if lzma is None:
			raise RuntimeError('XZ-compressed EPG but no lzma module available')
		return lzma.decompress(data)
	# gzip header sometimes embedded by URL .gz/.xz extension even without magic
	if url.endswith('.gz') and len(data) > 2:
		try:
			return gzip.GzipFile(fileobj=io.BytesIO(data)).read()
		except Exception:
			pass
	return data


# -------------------------------------------------
# M3UProvider
# -------------------------------------------------
class M3UProvider(object):
	"""
	External M3U + XMLTV content provider.

	Usage:
		p = M3UProvider(m3u_url='http://...', epg_url='http://...', log=print)
		p.fetch_and_parse()
		for cat in p.get_categories():
			for ch in p.get_channels_by_category(cat):
				...

	Note: the `http_auth` and `user_agent` parameters were removed - no caller
	set them (auth goes via the token in the URL).
	"""

	def __init__(self, m3u_url, epg_url=None, timeout=30, log=None):
		self.m3u_url = m3u_url
		self.epg_url = epg_url or ''
		self.timeout = timeout
		self.log = log or (lambda *a, **k: None)

		# Parsed state
		self._channels = []          # list of dicts
		self._categories = []        # ordered unique categories
		self._raw_m3u_bytes = b''
		self._raw_epg_bytes = b''

	# ------------------ HTTP helpers ------------------

	def _build_request(self, url):
		req = Request(url)
		req.add_header('User-Agent', _DEFAULT_UA)
		req.add_header('Accept', '*/*')
		return req

	def _http_get_bytes(self, url):
		if '@' in (urlparse(url).netloc or ''):
			# urllib doesn't support it and its error text (written to the log) contains the password
			raise ValueError('name and password in front of the server address are not supported')
		req = self._build_request(url)
		resp = urlopen(req, timeout=self.timeout)
		try:
			return resp.read()
		finally:
			try:
				resp.close()
			except Exception:
				pass

	# ------------------ Public fetch API ------------------

	def fetch_and_parse(self, fetch_epg=True):
		"""Download M3U + (optionally) XMLTV. Populate channel list."""
		if not self.m3u_url:
			raise ValueError('M3U URL is empty')

		t0 = time.time()
		self.log('[M3U] Fetching playlist: %s' % mask_url(self.m3u_url))
		self._raw_m3u_bytes = self._http_get_bytes(self.m3u_url)
		txt = _strip_bom(_decode_bytes(self._raw_m3u_bytes))
		self._parse_m3u_text(txt)
		self.log('[M3U] Parsed %d channels in %d categories (%.1fs)' %
		         (len(self._channels), len(self._categories), time.time() - t0))

		# Post-process: add auth token to tvg-logo URLs that point to same
		# host as M3U URL (e.g. TVH /imagecache/175 needs ?auth=<token>)
		self._auth_tvg_logos()

		if fetch_epg and self.epg_url:
			self.fetch_epg()

	def fetch_epg(self, epg_url=None):
		"""Downloads the XMLTV into self._raw_epg_bytes (without parsing). Split out of
		fetch_and_parse so the manager can derive the EPG URL only AFTER the playlist is
		parsed (looks_like_tvh_playlist guard). Returns True on success; errors are
		logged and False is returned."""
		if epg_url:
			self.epg_url = epg_url
		if not self.epg_url:
			return False
		try:
			t1 = time.time()
			self.log('[M3U] Fetching EPG: %s' % mask_url(self.epg_url))
			raw = self._http_get_bytes(self.epg_url)
			self._raw_epg_bytes = raw
			# validation for diagnostics - when the response is corrupt,
			# _maybe_decompress raises an exception that is caught below
			# and logged. _raw_epg_bytes stays set (m3u_manager decompresses
			# itself on injection).
			_maybe_decompress(raw, self.epg_url)
			self.log('[M3U] EPG fetched OK, %d bytes (%.1fs)' %
			         (len(raw), time.time() - t1))
			return True
		except Exception as e:
			self.log('[M3U] EPG fetch/parse failed: %s' % e)
			return False

	# ------------------ Parsers ------------------

	def _parse_m3u_text(self, text):
		"""Parse M3U / extended M3U into self._channels."""
		self._channels = []
		self._categories = []
		seen_cats = {}  # name -> index

		lines = text.replace('\r\n', '\n').replace('\r', '\n').split('\n')
		current = None
		line_idx = 0

		while line_idx < len(lines):
			ln = lines[line_idx].strip()
			line_idx += 1

			if not ln:
				continue

			# Skip M3U header
			if ln.startswith('#EXTM3U'):
				continue

			if ln.startswith('#EXTINF'):
				attrs, display_name = split_extinf(ln)
				if attrs is None:
					current = None
					continue
				# without a name after the comma take tvg-name; when there is none
				# either, skip the item
				if not display_name:
					display_name = (attrs.get('tvg-name') or '').strip()
				if not display_name:
					current = None
					continue

				current = {
					'name': display_name,
					'tvg_id': attrs.get('tvg-id', '').strip(),
					'tvg_name': attrs.get('tvg-name', display_name).strip(),
					'tvg_logo': attrs.get('tvg-logo', '').strip(),
					'tvg_chno': attrs.get('tvg-chno', '').strip(),
					'group': (attrs.get('group-title', '') or 'Uncategorized').strip(),
					'radio': attrs.get('radio', 'false').lower() == 'true',
					'url': None,
					'_extra_headers': {},
				}
				continue

			# Extended M3U "vlc-style" header directives
			if ln.startswith('#EXTVLCOPT:') and current is not None:
				kv = ln[len('#EXTVLCOPT:'):].strip()
				if '=' in kv:
					k, v = kv.split('=', 1)
					k = k.strip().lower()
					v = v.strip()
					if k == 'http-user-agent':
						current['_extra_headers']['User-Agent'] = v
					elif k == 'http-referrer':
						current['_extra_headers']['Referer'] = v
				continue

			if ln.startswith('#KODIPROP:') and current is not None:
				continue  # ignored

			if ln.startswith('#'):
				continue  # other unsupported directives

			# Stream URL line
			if current is not None and (ln.startswith('http://') or
			                            ln.startswith('https://') or
			                            ln.startswith('rtmp://') or
			                            ln.startswith('rtsp://')):
				current['url'] = ln

				cat = current['group']
				if cat not in seen_cats:
					seen_cats[cat] = len(self._categories)
					self._categories.append(cat)

				self._channels.append(current)
				current = None

	# ------------------ Public accessor API ------------------

	def get_categories(self):
		return list(self._categories)

	def get_channels_by_category(self, category):
		return [c for c in self._channels if c['group'] == category]

	def get_all_channels(self):
		return list(self._channels)

	def channel_count(self):
		return len(self._channels)

	def _auth_tvg_logos(self):
		"""
		For tvg-logo URLs that come from the same host as the M3U URL (typically
		TVH /imagecache/), append the auth token from the M3U URL.

		The TVH /imagecache/N endpoint returns 401/403 without the auth token, so
		without this the picons couldn't be downloaded from a TVH M3U.
		"""
		if not self.m3u_url:
			return

		try:
			m3u_parsed = urlparse(self.m3u_url)
			m3u_qs = parse_qs(m3u_parsed.query or '')
			auth_token = ''
			for key in ('auth', 'ticket'):
				if key in m3u_qs and m3u_qs[key]:
					auth_token = m3u_qs[key][0]
					break

			if not auth_token:
				return  # the M3U URL has no token, nothing to add

			m3u_host = (m3u_parsed.netloc or '').lower()
			if not m3u_host:
				return

			updated = 0
			for ch in self._channels:
				logo = ch.get('tvg_logo', '') or ''
				if not logo:
					continue
				try:
					lp = urlparse(logo)
				except Exception:
					continue
				# only when the logo is from the same host as the M3U
				if (lp.netloc or '').lower() != m3u_host:
					continue
				# when it already has auth, don't add it again
				if 'auth=' in (lp.query or '') or 'ticket=' in (lp.query or ''):
					continue
				sep = '&' if lp.query else '?'
				ch['tvg_logo'] = logo + sep + 'auth=' + auth_token
				updated += 1

			if updated:
				self.log('[M3U] Auth-token appended to %d tvg-logo URLs '
				         '(same host as M3U)' % updated)
		except Exception as e:
			self.log('[M3U] _auth_tvg_logos failed: %s' % e)

	def apply_tag_mapping(self, channel_to_tag_map):
		"""
		Applies an external channel_id -> tag_name mapping to self._channels.
		Typically used with the URL based enrichment via /playlist/tags/auth
		(when there is no access to the /api/* endpoints).

		Argument:
		    channel_to_tag_map: dict {channel_id_str: tag_name_str}

		Returns the number of updated channels.
		"""
		updated = 0
		new_categories = []  # preserve insertion order
		_seen = set()

		# pattern for extracting the channel ID from a TVH stream URL
		ch_id_re = re.compile(
			r'/stream/(?:channelid|channel|service)/([^/?&]+)')

		for ch in self._channels:
			url = ch.get('url', '') or ''
			m = ch_id_re.search(url)
			if not m:
				continue
			ch_id = m.group(1)
			tag = channel_to_tag_map.get(ch_id)
			if not tag:
				continue
			# override only when 'Uncategorized' or empty
			current = ch.get('group') or ''
			if current and current.lower() not in ('uncategorized', 'unknown', ''):
				continue
			ch['group'] = tag
			updated += 1

		# Rebuild categories list to reflect new tags
		for ch in self._channels:
			g = ch.get('group') or 'Uncategorized'
			if g not in _seen:
				_seen.add(g)
				new_categories.append(g)
		self._categories = new_categories

		return updated
