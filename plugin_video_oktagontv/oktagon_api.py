# -*- coding: utf-8 -*-
#
# OKTAGON.tv catalogue API (api.oktagonmma.com) - verified from HAR.
# It is public (no login). Returns items of type:
#   STREAM = live broadcast / event, VIDEO = recording/VOD, BUNDLE / PASS = packages/subscriptions.
# Every item carries videoSourceType="TIVIO" and videoSource=<Tivio video id>, which is
# then played via Tivio getSourceUrl (see oktagontv.py).
#
# Only the /banners endpoint of this API is used (live broadcasts, recordings, packages). The
# Tournaments / Fights / Shows navigation and the list of fights in an event go directly through
# Tivio (Firestore and cloud functions) - see oktagontv.py.
#
# Since 12/2026 an item can carry redirectRules: in the listed countries OKTAGON doesn't sell or
# play the broadcast itself and sends the viewer to a partner service. The viewer's country comes
# from /info (decided by the server from the IP address).

from time import time

LANGS = ['sk', 'cs', 'en']


class OktagonApi(object):
	BASE = "https://api.oktagonmma.com/v1"

	def __init__(self, content_provider):
		self.cp = content_provider
		self.req_session = self.cp.get_requests_session()
		self.country = None
		self.country_time = 0

	# ##################################################################################################################

	def get_country(self):
		# country of the viewer as OKTAGON sees it (two letter code) or None
		if self.country is None or time() - self.country_time > 3600:
			try:
				self.country = ((self._get('/info') or {}).get('result') or {}).get('country') or ''
			except Exception as e:
				self.cp.log_error("OKTAGON country lookup failed: %s" % str(e))
				self.country = ''
			self.country_time = time()
		return self.country or None

	# ##################################################################################################################

	def redirect_rule(self, item):
		# rule that sends viewers from this country to a partner service, or None
		rules = item.get('redirect_rules')
		if not rules:
			return None
		country = self.get_country()
		if not country:
			return None
		for rule in rules:
			if country in (rule.get('countries') or []) and rule.get('title'):
				return rule
		return None

	# ##################################################################################################################

	def _get(self, path, params=None):
		resp = self.req_session.get(self.BASE + path, params=params, headers={'Referer': 'https://oktagon.tv/'})
		resp.raise_for_status()
		return resp.json()

	# ##################################################################################################################

	@staticmethod
	def lang_label(item):
		if isinstance(item, dict):
			for l in LANGS:
				if item.get(l):
					return item[l]
			# fallback - the first available value
			for v in item.values():
				if v:
					return v
			return ""
		return item or ""

	# ##################################################################################################################

	def _img(self, item):
		# prefer the detail/thumbnail/banner image; url is a dict by language
		for key in ('detailImage', 'image', 'thumbnailImage', 'mobileImage'):
			node = item.get(key)
			if node and isinstance(node.get('url'), dict):
				return self.lang_label(node['url'])
		return None

	# ##################################################################################################################

	def _parse_item(self, it):
		return {
			'id': it.get('id'),
			'slug': it.get('slug'),
			'event_id': it.get('eventId'),
			'event_tag_id': it.get('eventTagId'),
			'type': it.get('type'),                       # STREAM | VIDEO | BUNDLE | PASS
			'video_source_type': it.get('videoSourceType'),  # 'TIVIO'
			'video_source': it.get('videoSource'),        # Tivio video id -> getSourceUrl
			'start_date': it.get('startDate'),
			'title': self.lang_label(it.get('title', {})),
			'subtitle': self.lang_label(it.get('subTitle', {})),
			'plot': self.lang_label(it.get('descriptionShort') or it.get('descriptionLong') or {}),
			'img': self._img(it),
			'redirect_rules': [
				{'countries': r.get('countries') or [], 'title': r.get('destinationTitle'), 'url': r.get('redirectUrl')}
				for r in (it.get('redirectRules') or []) if isinstance(r, dict)
			],
		}

	# ##################################################################################################################

	def get_banners(self, types=None, promoted=None, lang='sk'):
		# types: list from ['STREAM','VIDEO','BUNDLE','PASS']; promoted: True/False/None
		params = []
		for i, t in enumerate(types or []):
			params.append(('types[%d]' % i, t))
		if promoted is not None:
			params.append(('promoted', 'true' if promoted else 'false'))
		params.append(('onlyLanguages[0]', lang))
		params.append(('sort[0][key]', 'startDate'))
		params.append(('sort[0][direction]', 'desc'))

		data = self._get('/banners', params=params)
		return [self._parse_item(x) for x in data]
