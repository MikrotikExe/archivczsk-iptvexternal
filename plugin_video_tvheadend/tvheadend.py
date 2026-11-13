# -*- coding: utf-8 -*-
"""
Tvheadend HTTP API client.

Compatibility: Python 2.7 + Python 3.x
- urllib parse imports via tools_archivczsk.six (preferred) or direct fallbacks
- queue/Queue compat
- threading is stdlib, available everywhere
"""

import os
import re
import time
import threading

# --------------------------------------------------------------------------
# urllib compat (py2/py3)
# --------------------------------------------------------------------------
try:
	from tools_archivczsk.six.moves.urllib.parse import urlparse
except Exception:
	try:
		from urllib.parse import urlparse
	except ImportError:
		from urlparse import urlparse

# --------------------------------------------------------------------------
# Cache
# --------------------------------------------------------------------------
try:
	from tools_archivczsk.cache import ExpiringLRUCache
except Exception:
	ExpiringLRUCache = None

# --------------------------------------------------------------------------
# requests extras
# --------------------------------------------------------------------------
# Note: the stock requests.auth.HTTPDigestAuth isn't used - the plugin has its own
# HTTPDigestAuthMulti below (MD5 + SHA-256 + SHA-512-256).
try:
	from requests.auth import AuthBase as _RequestsAuthBase
except Exception:
	_RequestsAuthBase = object

import hashlib as _hashlib


# --------------------------------------------------------------------------
# Own Digest auth with MD5 / SHA-256 / SHA-512-256 support.
# Reason: requests.auth.HTTPDigestAuth reliably handles MD5 only. Newer Tvheadend
# versions offer the Digest hash types SHA-256 / SHA-512/256, which the stock
# HTTPDigestAuth can't handle -> the connection fails even with a correct password.
# This class reads the algorithm from the WWW-Authenticate header and computes the
# digest with the right hash (RFC 2617 for MD5, RFC 7616 for the SHA variants).
# Compatible with Python 2.7 and 3.x.
# --------------------------------------------------------------------------
def _digest_hash_factory(algorithm):
	"""Returns (hash_function, is_sess) by the algorithm name from the challenge."""
	algo = (algorithm or 'MD5').upper().strip()
	sess = algo.endswith('-SESS')
	if sess:
		algo = algo[:-5]
	if algo == 'SHA-256':
		def _h(data):
			return _hashlib.sha256(data).hexdigest()
	elif algo == 'SHA-512-256':
		def _h(data):
			try:
				return _hashlib.new('sha512_256', data).hexdigest()
			except (ValueError, TypeError):
				return _hashlib.sha256(data).hexdigest()
	else:
		def _h(data):
			return _hashlib.md5(data).hexdigest()
	return _h, sess


def _digest_to_bytes(s):
	if isinstance(s, bytes):
		return s
	return s.encode('utf-8')


def _digest_parse_challenge(header):
	"""Parses the WWW-Authenticate Digest header into a dict."""
	if header.lower().startswith('digest'):
		header = header[6:].strip()
	result = {}
	pattern = re.compile(r'(\w+)=(?:"([^"]*)"|([^,]+))')
	for m in pattern.finditer(header):
		key = m.group(1).lower()
		val = m.group(2) if m.group(2) is not None else m.group(3)
		result[key] = val.strip()
	return result


class HTTPDigestAuthMulti(_RequestsAuthBase):
	"""Digest auth with MD5/SHA-256/SHA-512-256. Drop-in for HTTPDigestAuth."""

	def __init__(self, username, password):
		self.username = username
		self.password = password
		self._nonce_count = 0
		self._last_challenge = {}

	def _build_header(self, method, url, challenge):
		path = url
		m = re.match(r'^[a-zA-Z]+://[^/]+(/.*)$', url)
		if m:
			path = m.group(1)
		elif not url.startswith('/'):
			path = '/' + url

		realm = challenge.get('realm', '')
		nonce = challenge.get('nonce', '')
		qop = challenge.get('qop')
		algorithm = challenge.get('algorithm', 'MD5')
		opaque = challenge.get('opaque')

		hfunc, is_sess = _digest_hash_factory(algorithm)

		ha1 = hfunc(_digest_to_bytes('%s:%s:%s' % (self.username, realm, self.password)))
		ha2 = hfunc(_digest_to_bytes('%s:%s' % (method, path)))

		self._nonce_count += 1
		nc = '%08x' % self._nonce_count
		cnonce = _hashlib.sha1(
			_digest_to_bytes(str(time.time()) + str(os.urandom(8)))
		).hexdigest()[:16]

		if is_sess:
			ha1 = hfunc(_digest_to_bytes('%s:%s:%s' % (ha1, nonce, cnonce)))

		if qop:
			resp_data = '%s:%s:%s:%s:%s:%s' % (ha1, nonce, nc, cnonce, 'auth', ha2)
			response = hfunc(_digest_to_bytes(resp_data))
		else:
			response = hfunc(_digest_to_bytes('%s:%s:%s' % (ha1, nonce, ha2)))

		parts = [
			'username="%s"' % self.username,
			'realm="%s"' % realm,
			'nonce="%s"' % nonce,
			'uri="%s"' % path,
			'response="%s"' % response,
		]
		if algorithm:
			parts.append('algorithm=%s' % algorithm)
		if opaque:
			parts.append('opaque="%s"' % opaque)
		if qop:
			parts.append('qop=auth')
			parts.append('nc=%s' % nc)
			parts.append('cnonce="%s"' % cnonce)
		return 'Digest ' + ', '.join(parts)

	def _handle_401(self, r, **kwargs):
		if r.status_code != 401:
			return r
		auth_header = r.headers.get('www-authenticate', '')
		if 'digest' not in auth_header.lower():
			return r
		challenge = _digest_parse_challenge(auth_header)
		self._last_challenge = challenge
		r.content
		r.close()
		prep = r.request.copy()
		try:
			prep.headers['Authorization'] = self._build_header(
				prep.method, prep.url, challenge)
		except Exception:
			return r
		_r = r.connection.send(prep, **kwargs)
		_r.history.append(r)
		_r.request = prep
		return _r

	def __call__(self, r):
		if self._last_challenge:
			try:
				r.headers['Authorization'] = self._build_header(
					r.method, r.url, self._last_challenge)
			except Exception:
				pass
		try:
			r.register_hook('response', self._handle_401)
		except Exception:
			pass
		return r


from tools_archivczsk.contentprovider.exception import AddonErrorException

from ._htsp_api import TvhHtspApiMixin
from ._stream_urls import TvhStreamUrlMixin
from ._data_api import TvhDataApiMixin
from ._picons import TvhPiconMixin
from ._common import pstate_of


class Tvheadend(TvhHtspApiMixin, TvhStreamUrlMixin, TvhDataApiMixin, TvhPiconMixin, object):
	"""
	Tvheadend server client.

	Two modes by the `connection_mode` setting:
	    - http (9981) - metadata via the REST JSON API
	    - htsp (9982) - metadata via the HTSP protocol (mixin TvhHtspApiMixin)
	Streaming goes through the HTTP endpoints on 9981 in BOTH modes
	(stream/channelid/, dvrfile/).
	"""

	PREFER_CHANNEL_STREAM = True
	USE_TITLE_PARAM = True

	STREAM_CH_ENDPOINT  = 'stream/channel/%s'
	STREAM_CHID_ENDPOINT = 'stream/channelid/%s'
	STREAM_SVC_ENDPOINT  = 'stream/service/%s'

	def __init__(self, cp):
		self.cp = cp
		# channel cache with a TTL of 60 seconds - one per instance, because every
		# configuration profile has its own server/user and so its own channel list
		self._channels_cache = ExpiringLRUCache(1, default_timeout=60) if ExpiringLRUCache else None
		self._ = cp._
		self.req = cp.get_requests_session()
		self._img_cache_dir = pstate_of(cp).img_cache_dir
		# HTSP mode: metadata cache (channels/tags/EPG/DVR from one fetch)
		self._htsp_meta = None
		self._htsp_meta_ts = 0
		self._htsp_meta_epg = None
		self._htsp_meta_epg_ts = 0
		# connection-limit refusal state + login check probe
		self._htsp_connlimit_ts = 0
		self._htsp_connlimit_msg = ''
		self._login_probe_http_ok = None
		self._login_probe_ts = 0
		# lock: so that two parallel HTSP fetches don't run at once (two EPG buffers
		# in the server RAM = OOM risk). The second waits and takes the fresh cache.
		import threading as _th
		self._htsp_fetch_lock = _th.Lock()
		try:
			if not os.path.isdir(self._img_cache_dir):
				os.makedirs(self._img_cache_dir)
		except Exception:
			pass
		# thread-safe auth handling
		# _apply_auth_to_session() mutates sess.auth. Background tasks (picon worker,
		# bouquet generator, EPG generator) may cross GUI calls and change the auth
		# between requests => 401/403 race.
		# Solution:
		#  - a per-Tvheadend lock (self._req_lock) protects the primary session
		#  - _auth_sig caches the current setting, _apply_auth_to_session() doesn't
		#    have to be called before every request - only when it changes
		self._req_lock = threading.RLock()
		self._auth_sig = None
		# picon initialisation starts lazily - not in __init__ so it doesn't block the GUI

	# ------------------------------------------------------------------
	# Helpers
	# ------------------------------------------------------------------

	def _timeout(self):
		# 0 = no timeout (a deliberate choice for big EPG exports, where the first
		# byte takes longer than 15 s). A negative/invalid value falls back to the
		# default 15 s, not to None.
		try:
			t = int(self.cp.get_setting('loading_timeout'))
		except Exception:
			t = 15
		if t < 0:
			t = 15
		return None if t == 0 else t

	def base_url(self):
		host = (self.cp.get_setting('host') or '').strip()
		if not host:
			raise AddonErrorException(self._("Missing Tvheadend server address in settings."))

		if host.startswith('http://') or host.startswith('https://'):
			u = urlparse(host)
			scheme = u.scheme
			hostname = u.hostname or ''
			# the default port is 9981 for both schemes (https without a port used to
			# get 9982, the HTSP port - the HTTP API doesn't listen there, so
			# "https://host" without a port always failed). When the user has HTTPS on
			# another port, it is given directly in the URL.
			port = str(u.port or 9981)
			return '%s://%s:%s' % (scheme, hostname, port)

		port = str(self.cp.get_setting('port') or '9981').strip()
		# bool("false") is True - when the framework returns a string (older
		# settings format), HTTPS would get enabled by itself.
		raw_https = self.cp.get_setting('use_https')
		if isinstance(raw_https, bool):
			use_https = raw_https
		else:
			use_https = str(raw_https or '').strip().lower() in ('1', 'true', 'yes', 'on')
		scheme = 'https' if use_https else 'http'
		return '%s://%s:%s' % (scheme, host, port)

	def _auth_signature(self):
		"""Returns a tuple identifying the current auth settings.
		Used for the cache invalidation in _apply_auth_to_session()."""
		try:
			return (
				(self.cp.get_setting('username') or '').strip(),
				(self.cp.get_setting('password') or ''),
				(self.cp.get_setting('http_auth_mode') or 'auto').strip().lower(),
			)
		except Exception:
			return None

	def _apply_auth_to_session(self, sess=None, force=False):
		"""Sets the authentication on the session (default self.req).

		When the target session is self.req (shared), idempotently - when the auth
		signature didn't change, nothing is done. This + the RLock protects against
		race conditions of parallel background tasks.
		"""
		if sess is None or sess is self.req:
			sess = self.req
			with self._req_lock:
				sig = self._auth_signature()
				if not force and sig == self._auth_sig and self._auth_sig is not None:
					return
				self._do_apply_auth(sess, sig)
				self._auth_sig = sig
			return

		# external session (e.g. the picon worker) - not shared, no cache
		sig = self._auth_signature()
		self._do_apply_auth(sess, sig)

	def _do_apply_auth(self, sess, sig):
		"""The actual setting of .auth on the session."""
		if sig is None:
			user, pwd, mode = '', '', 'auto'
		else:
			user, pwd, mode = sig

		if not user or mode == 'none':
			sess.auth = None
			return
		if mode in ('digest', 'auto'):
			# own digest auth with MD5/SHA-256/SHA-512-256 support.
			# The stock requests HTTPDigestAuth handles MD5 only - hence our own.
			sess.auth = HTTPDigestAuthMulti(user, pwd)
		else:
			sess.auth = (user, pwd)

	def _url(self, path):
		path = (path or '').lstrip('/')
		return self.base_url().rstrip('/') + '/' + path

	def invalidate_auth_cache(self):
		"""Call when the settings change (login_data_changed) - forces a
		re-apply on the next api_get."""
		with self._req_lock:
			self._auth_sig = None

	# ------------------------------------------------------------------
	# API volania
	# ------------------------------------------------------------------

	# retry-with-backoff for transient errors.
	# Without it a single 502/503 or TCP timeout -> AddonErrorException -> the
	# whole bouquet / EPG / picon scan refresh fails. Now it is tried 3x with
	# exponential backoff (0.5s, 1s, 2s), which survives an EPG scan blip in
	# Tvheadend without impact on the user.
	_RETRY_ATTEMPTS = 3
	_RETRY_BACKOFF_BASE = 0.5  # seconds
	_RETRY_STATUS_CODES = (500, 502, 503, 504, 408, 429)

	def api_get(self, path, params=None, timeout_override=None):
		"""HTTP GET on a TVH API endpoint.

		timeout_override: when given, it is used instead of _timeout() (setting
		'loading_timeout', default 15s). Useful for check_login, which wants to fail
		fast (5s instead of 15s, the recovery is done by a background poll).
		"""
		url = self._url(path)
		last_err = None
		req_timeout = timeout_override if timeout_override is not None else self._timeout()
		for attempt in range(self._RETRY_ATTEMPTS):
			# auth + request must be under one lock - otherwise another thread
			# may switch the auth between _apply_auth and self.req.get
			with self._req_lock:
				self._apply_auth_to_session()
				try:
					resp = self.req.get(url, params=params or {},
					                    timeout=req_timeout)
				except Exception as e:
					last_err = e
					resp = None

			if resp is not None:
				status = getattr(resp, 'status_code', 0)
				if status == 200:
					try:
						return resp.json()
					except Exception:
						raise AddonErrorException(
							self._("Tvheadend returned invalid JSON."))
				if status not in self._RETRY_STATUS_CODES:
					# 401/403/404 etc. - no point retrying
					try:
						resp.raise_for_status()
					except Exception as e:
						raise AddonErrorException('%s\n%s' % (
							self._("Tvheadend API request failed."), str(e)))
				last_err = Exception("HTTP %s for %s" % (status, url))

			# retry with backoff
			if attempt < self._RETRY_ATTEMPTS - 1:
				try:
					time.sleep(self._RETRY_BACKOFF_BASE * (2 ** attempt))
				except Exception:
					pass

		raise AddonErrorException('%s\n%s' % (
			self._("Tvheadend API request failed."),
			str(last_err) if last_err else 'unknown error'))

	def api_get_all(self, path, params=None, page_limit=500):
		"""Automatic paging - returns all records."""
		params = dict(params or {})
		start  = int(params.get('start', 0))
		limit  = int(params.get('limit', page_limit)) or page_limit

		entries = []
		total   = None
		for _ in range(200):
			params['start'] = start
			params['limit'] = limit
			data = self.api_get(path, params)
			page = data.get('entries') or []
			entries.extend(page)

			if total is None:
				try:
					total = int(data.get('total'))
				except Exception:
					total = None

			if total is not None and len(entries) >= total:
				break
			if not page or len(page) < limit:
				break
			start += limit

		return entries

	# ------------------------------------------------------------------
	# Login
	# ------------------------------------------------------------------

	def is_configured(self):
		host = (self.cp.get_setting('host') or '').strip()
		user = (self.cp.get_setting('username') or '').strip()
		pwd  = (self.cp.get_setting('password') or '')
		return bool(host and user and pwd)

	# short timeout for check_login (5s). For an idle TVH server we want to
	# fail fast (no 15s GUI hangs) - the recovery is done by a background poll
	# in provider._maybe_start_fast_recovery_poll.
	_CHECK_LOGIN_TIMEOUT = 5

	def check_login(self, force_reauth=False):
		"""Verifies the connection by calling /api/serverinfo. Raises on error.

		force_reauth=True invalidates the auth signature before the call, so
		_apply_auth_to_session() re-instantiates HTTPDigestAuth. Used in
		provider._check_tvh_silent on the auto-retry after the first failure -
		handles the digest auth nonce expiry (the TVH server drops the nonce after
		N minutes idle and requires a re-negotiation; requests can do it, but the
		state occasionally stays stale between threads).
		"""
		if force_reauth:
			try:
				self.invalidate_auth_cache()
			except Exception:
				pass
		if self.is_htsp_mode():
			return self._check_login_htsp_mode()
		self.api_get('api/serverinfo', params={},
		             timeout_override=self._CHECK_LOGIN_TIMEOUT)
		return True

	# In HTSP mode the availability check used to be done by a full HTSP
	# handshake. The watchdog calls it every 5 minutes, which is 288 needless
	# TCP+auth connections a day (measured in the log: 686 connections in two days,
	# exactly 12 an hour). Worse - the HTTP API endpoints `api/*` in Tvheadend DO
	# NOT go through the connection limiter (tcp_connection_launch is called only
	# by the stream/dvrfile/HTSP/SAT>IP paths), so the HTTP check passes even when
	# HTSP refuses. Therefore: try HTTP first, HTSP only as a fallback.
	# The probe result is remembered, so a server without HTTP access doesn't get
	# a needless pair of attempts on every check.
	_HTTP_PROBE_RETRY_SEC = 3600

	def _check_login_htsp_mode(self):
		import time as _t
		now = _t.time()
		http_ok = getattr(self, '_login_probe_http_ok', None)
		probe_ts = getattr(self, '_login_probe_ts', 0)
		if http_ok is False and (now - probe_ts) > self._HTTP_PROBE_RETRY_SEC:
			http_ok = None   # retry HTTP after an hour
		if http_ok is not False:
			try:
				self.api_get('api/serverinfo', params={},
				             timeout_override=self._CHECK_LOGIN_TIMEOUT)
				if http_ok is not True:
					self._log('connection check goes via HTTP api/serverinfo '
					          '(does not use the connection limit)')
				self._login_probe_http_ok = True
				self._login_probe_ts = now
				return True
			except Exception as e:
				self._login_probe_http_ok = False
				self._login_probe_ts = now
				self._log('HTTP check unavailable (%s) - switching to HTSP '
				          'handshake' % e)
		# fallback: full HTSP handshake
		from . import htsp as _htsp
		host, port, user, pwd = self._htsp_params()
		client = _htsp.HTSPClient(host, port, user, pwd, cp=self.cp,
		                          timeout=self._CHECK_LOGIN_TIMEOUT)
		try:
			client.connect()   # raises when the auth/connection fails
		except _htsp.HTSPConnectionLimit as e:
			# the server runs, it is only busy - that is not a login failure.
			self._note_connlimit(e)
			return True
		client.close()
		self._clear_connlimit()
		return True

	# ------------------------------------------------------------------
	# Stream URL
	# ------------------------------------------------------------------





	def _log(self, msg):
		"""Log to archivCZSK.log via the framework."""
		try:
			if self.cp is not None and hasattr(self.cp, 'log_info'):
				self.cp.log_debug(str(msg))
		except Exception:
			pass













