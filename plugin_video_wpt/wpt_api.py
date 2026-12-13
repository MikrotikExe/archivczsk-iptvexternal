# -*- coding: utf-8 -*-
# Client for worldpokertour.tv. The site runs on the OTTera platform - the same API the web player uses.
import re
import json
from time import time, timezone, altzone, daylight, localtime

try:
	from urllib import quote
except ImportError:
	from urllib.parse import quote

SITE = 'https://www.worldpokertour.tv'
API = 'https://api-ott.worldpokertour.tv'

# Public site token, published in the page HTML (drupal settings). Used only if the page can't be loaded.
FALLBACK_TOKEN = 'mn1ZsVI8Xzh7p6hSCI6eqrJmBOI'
FALLBACK_LINEAR_CHANNEL = '229'
FALLBACK_LIVE_VIDEO = '230'

TOKEN_TTL = 6 * 3600
CONFIG_TTL = 3600
PAGE_SIZE = 30


class WPTError(Exception):
	pass


def _unescape_js(s):
	# string taken from a JS literal: \/ \xNN \uNNNN
	s = s.replace('\\/', '/')
	s = re.sub(r'\\(?:x([0-9a-fA-F]{2})|u00([0-9a-fA-F]{2}))', lambda m: chr(int(m.group(1) or m.group(2), 16)), s)
	return s


def _int(value, default=0):
	try:
		return int(value)
	except Exception:
		return default


def _true(value):
	return str(value).lower() in ('true', '1')


class WPTApi(object):
	def __init__(self, cp):
		self.cp = cp
		self.req_session = cp.get_requests_session()
		self.req_session.headers.update({
			'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
			'Accept-Language': 'en',
		})
		self.token = None
		self.token_time = 0
		self.config = None
		self.config_time = 0

	# ##############################################################################################

	def get_token(self, force=False):
		if self.token and not force and time() - self.token_time < TOKEN_TTL:
			return self.token

		token = None
		try:
			resp = self.req_session.get(SITE + '/app', timeout=15)
			m = re.search(r'"cs_auth_token"\s*:\s*"([^"]+)"', resp.text)
			if m:
				token = m.group(1)
			else:
				self.cp.log_error("WPT: cs_auth_token not found in the page (HTTP %d)" % resp.status_code)
		except Exception as e:
			self.cp.log_error("WPT: failed to load the site token: %s" % str(e))

		self.token = token or self.token or FALLBACK_TOKEN
		self.token_time = time()
		return self.token

	# ##############################################################################################

	def _base_params(self):
		offset = -(altzone if daylight and localtime().tm_isdst > 0 else timezone)
		tz = '%s%02d%02d' % ('-' if offset < 0 else '', abs(offset) // 3600, (abs(offset) % 3600) // 60)
		return {
			'version': '14.0',
			'device_type': 'desktop',
			'platform': 'web',
			'partner': 'internal',
			'language': 'en',
			'connection': 'wifi',
			'timestamp': int(time()),
			'timezone': tz,
		}

	def _headers(self):
		return {
			'ottera-cs-auth': self.get_token(),
			'ottera-referrer': 'worldpokertour.tv',
			'Origin': SITE,
			'Referer': SITE + '/',
		}

	def call(self, endpoint, params=None, raw=False):
		p = self._base_params()
		p.update(params or {})

		resp = None
		for attempt in range(2):
			resp = self.req_session.get(API + '/' + endpoint, params=p, headers=self._headers(), timeout=20)
			if resp.status_code == 401 and attempt == 0:
				# the site token has changed - load a fresh one and try again
				self.cp.log_info("WPT: API returned 401, refreshing the site token")
				self.get_token(True)
				continue
			break

		if resp.status_code != 200:
			raise WPTError("HTTP %d (%s)" % (resp.status_code, endpoint))

		return resp.text if raw else resp.json()

	# ##############################################################################################

	def get_config(self):
		if self.config and time() - self.config_time < CONFIG_TTL:
			return self.config

		self.config = self.call('getconfiguration')
		self.config_time = time()
		return self.config

	def get_rows(self):
		"""Rows of the home page: [{'title', 'parent_id', 'parent_type'}]. User rows (favorites, ...) are skipped."""
		ret = []
		for section in self.get_config().get('sections') or []:
			for row in section.get('items') or []:
				if not isinstance(row, dict):
					continue
				params = row.get('parameters') or {}
				if row.get('endpoint') != 'getreferencedobjects' or str(params.get('for_user', '0')) == '1':
					continue
				if not params.get('parent_id'):
					continue
				ret.append({
					'title': (row.get('title') or '').strip(),
					'parent_id': str(params['parent_id']),
					'parent_type': params.get('parent_type') or 'collection',
				})
			if ret:
				break
		return ret

	def get_live_ids(self):
		"""Returns (linear channel id, live video id)."""
		channel_id = None
		video_id = None
		try:
			cfg = self.get_config()
			for section in cfg.get('sections') or []:
				for row in section.get('items') or []:
					if isinstance(row, dict) and row.get('endpoint') == 'getvideosegments':
						channel_id = (row.get('parameters') or {}).get('parent_id')
						break
				if channel_id:
					break
			video_id = cfg['services']['video']['linear_player']['current_object']['id']
		except Exception as e:
			self.cp.log_error("WPT: live ids not found in the configuration: %s" % str(e))

		return str(channel_id or FALLBACK_LINEAR_CHANNEL), str(video_id or FALLBACK_LIVE_VIDEO)

	# ##############################################################################################

	def _convert(self, obj):
		otype = obj.get('type')
		show_info = obj.get('show_info') or {}
		item = {
			'id': str(obj.get('id')),
			'type': otype if otype in ('collection', 'show') else 'video',
			'title': (obj.get('name') or '').strip(),
			'plot': obj.get('long_description') or obj.get('short_description') or '',
			'img': obj.get('widescreen_thumbnail_url') or obj.get('thumbnail_url') or obj.get('screencap_widescreen'),
			'count': _int(obj.get('child_count')),
			'duration': _int(obj.get('duration')),
			'year': _int(obj.get('year')),
			'season': _int(show_info.get('season_num')),
			'episode': _int(show_info.get('episode_num')),
			'locked': _true(obj.get('premium_content')) or _true(obj.get('is_premium')) or _true(obj.get('reg_users_only')),
		}
		return item

	def list_objects(self, parent_id, parent_type, start=0):
		"""Returns (items, total)."""
		data = self.call('getreferencedobjects', {
			'parent_id': parent_id,
			'parent_type': parent_type,
			'image_format': 'widescreen',
			'image_width': 640,
			'max': PAGE_SIZE,
			'start': start,
		})
		return [self._convert(o) for o in data.get('objects') or []], _int(data.get('total_results'))

	def search(self, keyword):
		data = self.call('search', {
			'key': keyword,
			'image_format': 'widescreen',
			'image_width': 640,
			'max': 100,
		})
		return [self._convert(o) for o in data.get('objects') or []]

	def get_epg(self, channel_id):
		data = self.call('getvideosegments', {
			'linear_channel_id': channel_id,
			'parent_id': channel_id,
			'parent_type': 'linear_channel',
			'max': 200,
		})
		ret = []
		for o in data.get('objects') or []:
			start = _int(o.get('segment_start_time'))
			end = _int(o.get('segment_end_time'))
			if not start or not end:
				continue
			ret.append({
				'start': start,
				'end': end,
				'title': (o.get('name') or '').strip(),
				'plot': o.get('long_description') or o.get('short_description') or '',
				'img': o.get('widescreen_thumbnail_url') or o.get('thumbnail_url'),
			})
		ret.sort(key=lambda x: x['start'])
		return ret

	# ##############################################################################################

	def get_stream_urls(self, video_id):
		"""
		Returns {'hls': url or None, 'mp4': url or None}. The player source list comes as JavaScript
		from embeddedVideoPlayer. The VOD address is signed for the IP of the requester.
		"""
		text = self.call('embeddedVideoPlayer', {
			'div_id': 'video_player',
			'content_page_url': SITE + '/app',
			'image_width': 1280,
			'max_bitrate': 10000,
			'h265': 0,
			'max_res': 1080,
			'id': video_id,
		}, raw=True)

		ret = {'hls': None, 'mp4': None}
		for key, name in (('hls', 'hls'), ('mp4', 'progressive')):
			m = re.search(r'playerSources\.' + name + r'''\s*=\s*\[\s*\{\s*["']?url["']?\s*:\s*(['"])(.+?)\1''', text)
			if m:
				ret[key] = _unescape_js(m.group(2))

		if not ret['hls'] and not ret['mp4']:
			# no sources - log what the server says (login needed, geo block, ...)
			m = re.search(r'(?:error|message)["\']?\s*[:=]\s*(["\'])(.+?)\1', text)
			self.cp.log_error("WPT: no player sources for video %s (%d bytes)%s" % (video_id, len(text), (': ' + m.group(2)) if m else ''))

		return ret
