# -*- coding: utf-8 -*-
#
# PlayLive.net catalogue (Streamonline platform).
#
# The whole offer is public and lives in a single file on the CDN:
#   https://cdn.streamonline.pro/playlive-net/offer.json
# It has two arrays:
#   contents - descriptive data (titles, descriptions, posters, trailers) by contentId
#   products - sold items (PPV events, VOD), each referencing a contentId
#              and carrying variants (basic/premium) with prices and the event time
#
# No sign-in is needed to read the catalogue. Playing paid broadcasts requires sign-in
# by code (Smart TV device flow, connectDevice). Trailers are available without signing in.
#
# The code is written to run on Python 2 and 3 (older Enigma2 images).

import sys
import base64
import hashlib
import random
import json as json_mod
from time import time

LANGS = ['sk', 'cs', 'en', 'pl']

OFFER_URL = "https://cdn.streamonline.pro/playlive-net/offer.json"
API_BASE = "https://api.playlive.net"
REFERER = "https://playlive.net/"
ORIGIN = "https://playlive.net"
CACHE_SECONDS = 600
LIVE_NO_END_SECONDS = 6 * 3600  # assumed event length when the offer gives no end time

# Request signing keys - baked into their web script. The signature is only a check that
# the request came from their client; it has nothing to do with the sign-in.
SIGN_KEYS = [
	"1058b45d-53a9-4e25-a47a-132fd046b6d4",
	"a897eced-b8f9-459f-851c-fae95c96632a",
	"ec1ea5f1-722e-46c6-afb6-a10f6d7d1415",
	"69523de2-0673-4dad-98a1-bb49fe5ad78b",
	"9f76209c-8037-44be-8ae0-ec4ce23af8a6",
	"84055283-aff3-4749-a1a7-40ffccf643d0",
	"d41cba3b-2133-499a-910b-f7422d0271b3",
	"9cd39efd-8c63-4bf7-b764-7cc33b5d13b4",
	"e57df921-2768-4382-bf26-ac047d404f73",
	"a4467403-b7f5-476e-b536-f9549b1710fc",
]


# ##################################################################################################################

def error_text(e):
	"""Exception text safe for Python 2 and 3 (py2 str() fails on non-ASCII)."""
	msg = None
	try:
		if getattr(e, 'args', None):
			msg = e.args[0]
	except Exception:
		msg = None

	if msg is None:
		msg = e

	if sys.version_info[0] == 2:
		try:
			return unicode(msg)  # noqa: F821 - exists only on py2
		except Exception:
			return ''

	try:
		return str(msg)
	except Exception:
		return ''


def norm_text(text):
	"""Lower case without diacritics - for searching. Works on py2 and py3."""
	if not text:
		return ''

	if sys.version_info[0] == 2:
		string_type = unicode  # noqa: F821 - exists only on py2
	else:
		string_type = str

	if not isinstance(text, string_type):
		try:
			text = text.decode('utf-8')
		except Exception:
			try:
				return text.lower()
			except Exception:
				return ''

	try:
		import unicodedata
		text = unicodedata.normalize('NFKD', text)
		text = u''.join([c for c in text if not unicodedata.combining(c)])
	except Exception:
		pass

	return text.lower()


def lang_value(node):
	"""Values in offer.json are dicts by language ({'pl': ..., 'en': ...})."""
	if isinstance(node, dict):
		for l in LANGS:
			if node.get(l):
				return node[l]
		for v in node.values():
			if v:
				return v
		return ''

	return node or ''


# ##################################################################################################################

class PlayLiveApi(object):
	def __init__(self, content_provider):
		self.cp = content_provider
		self.req_session = self.cp.get_requests_session()
		self._offer = None
		self._offer_time = 0

	# ##################################################################################################################

	def load_offer(self, force=False):
		if self._offer and not force and (time() - self._offer_time) < CACHE_SECONDS:
			return self._offer

		url = OFFER_URL + '?t=%d' % int(time() * 1000)
		response = self.req_session.get(url, headers={'Referer': REFERER}, timeout=30)
		response.raise_for_status()
		data = response.json()

		contents = {}
		for c in data.get('contents') or []:
			if c.get('id') is not None:
				contents[str(c['id'])] = c

		items = []
		for p in data.get('products') or []:
			item = self._parse_product(p, contents)
			if item:
				items.append(item)

		self._offer = items
		self._offer_time = time()
		self.cp.log_info("PlayLive offer loaded: %d products, %d contents" % (len(items), len(contents)))
		return items

	# ##################################################################################################################

	def _parse_product(self, product, contents):
		content = contents.get(str(product.get('contentId'))) or {}
		meta = content.get('meta') or {}

		title = lang_value(meta.get('title')) or lang_value((product.get('meta') or {}).get('title'))
		if not title:
			title = product.get('route') or product.get('id') or ''

		start, end = self._event_times(product)

		return {
			'id': str(product.get('id')),
			'types': product.get('type') or [],
			'live': 'live' in (product.get('type') or []),
			'title': title,
			'subtitle': lang_value(meta.get('label')) or lang_value(meta.get('subtitle')),
			'plot': lang_value(meta.get('desc')) or lang_value(meta.get('shortDesc')),
			'img': lang_value(meta.get('posterLandscapeUrl')) or lang_value(meta.get('posterPortraitUrl')),
			'location': lang_value(meta.get('eventLocation')),
			'duration': meta.get('duration') or 0,
			'trailers': self._trailers(meta),
			'start': start,
			'end': end,
			'created': product.get('created') or 0,
			'prices': self._prices(product),
		}

	# ##################################################################################################################

	@staticmethod
	def _trailers(meta):
		ret = []
		for node in (meta.get('trailers'), meta.get('trailer')):
			if isinstance(node, list):
				ret.extend([t for t in node if t])
			elif isinstance(node, dict):
				value = lang_value(node)
				if isinstance(value, list):
					ret.extend([t for t in value if t])
				elif value:
					ret.append(value)
			elif node:
				ret.append(node)

		# only directly playable manifests / files
		# (on py2 the json gives unicode strings, hence not isinstance(t, str))
		out = []
		for t in ret:
			try:
				ok = ('.m3u8' in t or '.mpd' in t or t.endswith('.mp4'))
			except TypeError:
				ok = False
			if ok:
				out.append(t)

		return out

	# ##################################################################################################################

	@staticmethod
	def _event_times(product):
		start = 0
		end = 0
		for v in product.get('variants') or []:
			live = (v.get('accessPolicy') or {}).get('live') or {}
			if not isinstance(live, dict):
				continue
			s = live.get('eventStartsAt') or 0
			e = live.get('eventEndsAt') or 0
			if s and (not start or s < start):
				start = s
			if e and e > end:
				end = e

		return int(start / 1000) if start else 0, int(end / 1000) if end else 0

	# ##################################################################################################################

	@staticmethod
	def _prices(product):
		"""Returns a list of (variant name, price as text) from the currently valid price policy."""
		now = int(time() * 1000)
		ret = []

		for v in product.get('variants') or []:
			vmeta = v.get('meta') or {}
			name = vmeta.get('tag') or v.get('id') or ''
			amount = None
			currency = None

			for policy in v.get('pricePolicy') or []:
				valid = policy.get('valid') or {}
				if valid.get('from') and valid['from'] > now:
					continue
				if valid.get('to') and valid['to'] < now:
					continue
				for region in policy.get('regions') or []:
					cur = region.get('currency') or {}
					for code in ('EUR', 'CZK', 'PLN'):
						node = cur.get(code)
						if not node:
							continue
						for channel in node.values():
							if isinstance(channel, dict) and channel.get('amount') is not None:
								amount = channel['amount']
								currency = code
								break
						if amount is not None:
							break
					if amount is not None:
						break
				if amount is not None:
					break

			if amount is not None:
				ret.append((name, '%s %s' % (amount, currency)))

		return ret

	# ##################################################################################################################

	def get_items(self, kind=None):
		"""kind: 'now' | 'upcoming' | 'live_archive' | 'vod' | None (everything)"""
		items = self.load_offer()
		now = int(time())

		if kind == 'now':
			# an event without an end time counts as running for at most LIVE_NO_END_SECONDS from its start
			ret = [i for i in items if i['start'] and i['start'] - 1800 <= now and
			       (i['end'] or i['start'] + LIVE_NO_END_SECONDS) >= now]
			ret.sort(key=lambda i: i['start'])
		elif kind == 'upcoming':
			ret = [i for i in items if i['start'] and i['start'] - 1800 > now]
			ret.sort(key=lambda i: i['start'])
		elif kind == 'live_archive':
			ret = [i for i in items if i['live'] and (not i['start'] or i['start'] <= now)]
			ret.sort(key=lambda i: (i['start'] or i['created']), reverse=True)
		elif kind == 'vod':
			ret = [i for i in items if not i['live']]
			ret.sort(key=lambda i: i['created'], reverse=True)
		else:
			ret = list(items)
			ret.sort(key=lambda i: (i['start'] or i['created']), reverse=True)

		return ret

	# ##################################################################################################################

	def search(self, keyword):
		needle = norm_text(keyword)
		if not needle:
			return []

		ret = []
		for i in self.load_offer():
			if needle in norm_text(i['title']) or needle in norm_text(i.get('subtitle') or ''):
				ret.append(i)

		ret.sort(key=lambda i: (i['start'] or i['created']), reverse=True)
		return ret

	# ##################################################################################################################
	# Sign-in and account
	# ##################################################################################################################
	# Sign-in by code (Smart TV device flow) - WITHOUT captcha.
	#
	# The same flow the Android TV app uses:
	#   1. The user signs in on playlive.net and clicks "Generate code" on /logcode
	#      -> gets a 6-digit code (valid ~5 min). The captcha is solved there by the browser as a human.
	#   2. Enters the code into the addon.
	#   3. The addon calls session/connectDevice {code, dt:"st"} -> the server returns a session.
	# The call is made without a sign-in (sessid:false) and the server requires no captcha token (_gcet).
	# ##################################################################################################################

	@staticmethod
	def _build_sessid(session):
		"""Builds the sessid from the session object: id.token.pk(.dt) - like their client."""
		sid = '%s.%s.%s' % (session.get('id') or '', session.get('token') or '', session.get('pk') or '')
		dt = session.get('dt')
		if dt:
			sid = '%s.%s' % (sid, dt)
		return sid

	def connect_device_with_code(self, code, dt='st'):
		"""Signs the device in with the 6-digit code from playlive.net/logcode. Returns the sessid.

		Raises Exception('bad_code') when the code doesn't exist / expired, otherwise the original error.
		"""
		payload = self.sign({'code': str(code).strip(), 'dt': dt})

		response = self.req_session.post(
			API_BASE + '/session/connectDevice', json=payload, timeout=20,
			headers={'Referer': REFERER, 'Origin': ORIGIN, 'Content-Type': 'application/json'})
		response.raise_for_status()
		result = response.json() or {}

		errors = result.get('error')
		if errors:
			if isinstance(errors, list):
				for err in errors:
					code_str = (err.get('code') or '').upper()
					if 'DEVICE_NOT_FOUND' in code_str or 'NOT_FOUND' in code_str or 'EXPIRED' in code_str:
						raise Exception('bad_code')
			self._raise_api_error(result, 'connect_device_failed')

		data = result.get('data') or {}
		session = data.get('session') or {}
		if not session.get('id'):
			raise Exception('bad_code')

		return self._build_sessid(session)

	@staticmethod
	def _js_str(value):
		# Object.values(...).join('|') in JS - null/undefined are an empty string
		if value is None:
			return ''
		if value is True:
			return 'true'
		if value is False:
			return 'false'
		if isinstance(value, float) and value == int(value):
			return str(int(value))
		return '%s' % (value,)

	def sign(self, data):
		"""Adds ts, r and the signature t to the request body - like their web client."""
		keys = list(data.keys())
		count = len(keys)
		if count < 1:
			count = 1

		data['ts'] = int(time() * 1000)
		data['r'] = str(random.randint(10 ** 14, 10 ** 15 - 1))

		ordered = keys + ['ts', 'r']
		values = [self._js_str(data[k]) for k in ordered]
		raw = '%s::%s::%s' % ('|'.join(ordered), '|'.join(values), SIGN_KEYS[len(SIGN_KEYS) % count])

		digest = hashlib.sha1(raw.encode('utf-8')).digest()
		data['t'] = base64.b64encode(digest).decode('ascii')
		return data

	@staticmethod
	def _raise_api_error(result, default='API error'):
		"""PlayLive returns errors as an array [{type, code, msg}] - builds a readable exception from them.

		The resulting text contains the type and code (e.g. "E_SESSION/NOT_FOUND: Access denied!"),
		so the caller can tell an expired session from other errors.
		"""
		errors = result.get('error')
		parts = []
		if isinstance(errors, list):
			for err in errors:
				if isinstance(err, dict):
					parts.append('%s/%s: %s' % (err.get('type') or '', err.get('code') or '', err.get('msg') or ''))
		elif isinstance(errors, dict):
			parts.append('%s/%s: %s' % (errors.get('type') or '', errors.get('code') or '', errors.get('msg') or ''))

		raise Exception('; '.join(parts) or result.get('message') or default)

	def call_api(self, path, data=None, sign=True):
		payload = dict(data or {})
		if sign:
			payload = self.sign(payload)

		response = self.req_session.post(
			API_BASE + path, json=payload, timeout=20,
			headers={'Referer': REFERER, 'Origin': ORIGIN, 'Content-Type': 'application/json'})
		response.raise_for_status()
		result = response.json() or {}

		if result.get('error'):
			self._raise_api_error(result)

		return result.get('data') or {}

	def get_user(self, session_id):
		"""Returns the account data including the purchased licenses."""
		data = self.call_api('/users/me', {'_sessid': session_id})
		return data.get('user') or {}

	def get_licenses(self, session_id):
		"""Purchased items: (product_id, title, variant, valid until in seconds)."""
		user = self.get_user(session_id)
		ret = []

		for lic in user.get('licenses') or []:
			product = lic.get('product') or {}
			valid_to = lic.get('validTo') or 0
			access = lic.get('accessTill') or {}
			if isinstance(access, dict):
				for value in access.values():
					if value and value > valid_to:
						valid_to = value

			ret.append({
				'product_id': str(product.get('id') or ''),
				'title': product.get('title') or '',
				'variant': product.get('variantId') or '',
				'valid_to': int(valid_to / 1000) if valid_to else 0,
			})

		ret.sort(key=lambda i: i['valid_to'], reverse=True)
		return user, ret

	# ##################################################################################################################

	def get_item(self, product_id):
		for i in self.load_offer():
			if i['id'] == str(product_id):
				return i
		return None

	# ##################################################################################################################
	# Stream - calling /product/watch and decoding the response
	# ##################################################################################################################

	@staticmethod
	def _decrypt_response(data_bytes, session_id, etas_header):
		"""Decrypts the binary response of /product/watch.

		Encryption: XOR with the key (UUID part of session_id) + index + etas.
		After decryption: a UTF-8 string split by '#', the first and last segments
		are padding, the middle is JSON.
		"""
		key = session_id.split('.')[0]
		if sys.version_info[0] >= 3:
			key = key.encode('utf-8')

		etas = int(etas_header)
		result = bytearray(data_bytes)

		for i in range(len(result)):
			if sys.version_info[0] >= 3:
				k = key[i % len(key)]
			else:
				k = ord(key[i % len(key)])
			result[i] = (result[i] ^ (k + i + etas)) % 256

		decoded = result.decode('utf-8')
		parts = decoded.split('#')
		# the first and last segments are padding (parts of session_id)
		if len(parts) >= 3:
			parts.pop(0)
			parts.pop(-1)
		json_str = '#'.join(parts)
		return json_mod.loads(json_str)

	def get_stream(self, session_id, product_id):
		"""Calls /product/watch and returns the stream data including the license URL.

		Returns a dict with keys:
		  url         - MPD manifest URL
		  license_url - license proxy URL (with the lap parameter)
		"""
		payload = {
			'pid': str(product_id),
			'fp': '',
			'im': 0,
			'a': 'cs',
			'stype': 'DASH',
			'map': True,
			'_sessid': session_id,
		}
		payload = self.sign(payload)

		response = self.req_session.post(
			API_BASE + '/product/watch',
			json=payload,
			timeout=30,
			headers={
				'Referer': REFERER,
				'Origin': ORIGIN,
				'Content-Type': 'application/json',
			}
		)
		response.raise_for_status()

		content_type = response.headers.get('content-type', '')
		etas = response.headers.get('etas')

		if etas and 'octet-stream' in content_type:
			# encrypted response
			data = self._decrypt_response(response.content, session_id, etas)
		else:
			# unencrypted (fallback)
			data = response.json()

		if data.get('error'):
			self._raise_api_error(data, 'Stream error')

		stream_data = data.get('data') or {}
		pgm = stream_data.get('pgm') or {}
		sources = pgm.get('source') or []

		if not sources:
			raise Exception('No stream sources available')

		source = sources[0]
		protection = source.get('protection') or {}
		buy_drm = protection.get('buyDRM') or {}
		wv = buy_drm.get('widevine') or {}
		wmt = protection.get('wmtNagra') or {}

		# MPD URL - preferably from wmtNagra (contains the WMT token), fallback to source.url
		mpd_url = wmt.get('wmtUrl') or source.get('url') or ''

		return {
			'url': mpd_url,
			'license_url': wv.get('laProxyUrl') or '',
		}
