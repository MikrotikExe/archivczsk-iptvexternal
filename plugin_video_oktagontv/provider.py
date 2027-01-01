# -*- coding: utf-8 -*-
from tools_archivczsk.contentprovider.provider import CommonContentProvider
from tools_archivczsk.contentprovider.exception import LoginException
from tools_archivczsk.string_utils import _I, clean_html
from tools_archivczsk.http_handler.hls import stream_key_to_hls_url
from tools_archivczsk.http_handler.dash import stream_key_to_dash_url

import re
from time import time, strftime, localtime
from tools_archivczsk.date_utils import iso8601_to_timestamp
from .oktagontv import OktagonTV, error_text, to_text, safe_url
from .oktagon_api import OktagonApi
from .stream_keys import StreamKeys


# archivCZSK addons of the partner services OKTAGON redirects to (by host of the redirect URL)
PARTNER_ADDONS = (
	('play.joj.sk', 'plugin.video.jojplay'),
	('primaplus', 'plugin.video.primaplus'),
	('iprima.cz', 'plugin.video.primaplus'),
)


class OktagonTVContentProvider(CommonContentProvider):
	def __init__(self):
		CommonContentProvider.__init__(self, 'OktagonTV')
		self.login_settings_names = ('username', 'password')
		self.oktagontv = OktagonTV(self)   # Tivio side - login + playback (getSourceUrl)
		self.api = OktagonApi(self)         # OKTAGON catalogue (api.oktagonmma.com) - public
		self.tmp_dir = '/tmp/'
		self.stream_keys = StreamKeys()

	# ##################################################################################################################

	def login(self, silent):
		self.oktagontv.login()
		return True

	# ##################################################################################################################

	def root(self):
		self.add_search_dir()
		self.add_dir(self._("Live broadcasts / events"), cmd=self.list_catalog, kind='STREAM')
		self.add_dir(self._("Fights"), cmd=self.list_fights)
		self.add_dir(self._("Tournaments"), cmd=self.list_tournaments)
		self.add_dir(self._("Shows"), cmd=self.list_shows)
		self.add_dir(self._("Videos / recordings"), cmd=self.list_catalog, kind='VIDEO')
		self.add_dir(self._("Packages / PPV"), cmd=self.list_catalog, kind='BUNDLE')

	# ##################################################################################################################
	# Search (OKTAGON has no public search endpoint - filtered on the addon side)
	# ##################################################################################################################

	def search(self, keyword, search_id=None):
		try:
			result = self.oktagontv.search(keyword)
		except LoginException:
			raise
		except Exception as e:
			self.log_error("OKTAGON search error: %s" % error_text(e))
			self.show_error(self._("Failed to load catalog from OKTAGON."))
			return

		tags = result.get('tags') or []
		videos = result.get('videos') or []

		if not tags and not videos:
			self.show_info(self._("Nothing found."), noexit=True)
			return

		for it in tags:
			info_labels = {'plot': _strip_html(it.get('plot') or ''), 'title': it['title']}
			self.add_dir(it['title'], it.get('img'), info_labels, cmd=self.list_tag_videos, tag_id=it['id'])

		for it in videos:
			self.add_tivio_video(it)

	# ##################################################################################################################
	# Tivio screens and rows (the same structure the web shows)
	# ##################################################################################################################

	def list_row(self, row_id, page=0):
		try:
			items = self.oktagontv.get_row_items(row_id, page)
		except LoginException:
			raise
		except Exception as e:
			self.log_error("OKTAGON row %s error: %s" % (row_id, error_text(e)))
			self.show_error(self._("Failed to load catalog from OKTAGON."))
			return

		self.add_items(items, cmd_next=self.list_row, next_args={'row_id': row_id, 'page': page + 1})

	# ##################################################################################################################

	def add_items(self, items, cmd_next=None, next_args=None):
		if not items:
			self.show_info(self._("Nothing here yet."), noexit=True)
			return

		for it in items:
			itype = it.get('type')

			if itype == 'row':
				self.add_dir(it['title'], cmd=self.list_row, row_id=it['id'])
			elif itype in ('tag', 'series'):
				info_labels = {'plot': _strip_html(it.get('plot') or ''), 'title': it['title']}
				self.add_dir(it['title'], it.get('img'), info_labels, cmd=self.list_tag_videos, tag_id=it['id'])
			elif itype == 'video':
				self.add_tivio_video(it)
			elif itype == 'next':
				if cmd_next:
					self.add_next(cmd_next, **(next_args or {}))
			elif itype == 'tvChannel':
				# unsupported item (OKTAGON has no live TV channels)
				continue
			else:
				self.log_error("Unsupported OKTAGON item type: %s" % itype)

	# ##################################################################################################################
	# Fights: the same the web shows on /sk/fights - screen rows + latest fights
	# ##################################################################################################################

	def list_fights(self):
		# 1) latest fights directly from Firestore (independent of Tivio cloud functions)
		self.add_dir(self._("Latest"), cmd=self.list_latest)

		# 2) rows the web has on the Fights page (Tivio getRowsInScreen3)
		rows = 0
		try:
			for it in self.oktagontv.get_screen_items(self.oktagontv.client.SCREEN_FIGHTS):
				if it.get('type') == 'row':
					self.add_dir(it['title'], cmd=self.list_row, row_id=it['id'])
					rows += 1
		except LoginException:
			raise
		except Exception as e:
			self.log_error("OKTAGON fights screen error: %s" % error_text(e))

		# 3) fallback: if the rows didn't load, offer at least the tournaments (otherwise the list is in Tournaments)
		if rows == 0:
			self.log_info("Fights screen returned no rows - falling back to tournaments")
			for it in self._tournament_items():
				info_labels = {'plot': _strip_html(it.get('plot') or ''), 'title': it['title']}
				self.add_dir(it['title'], it.get('img'), info_labels, cmd=self.list_tag_videos, tag_id=it['id'])

	# ##################################################################################################################

	def list_latest(self):
		items = self.oktagontv.get_latest_videos()
		if not items:
			self.show_info(self._("Nothing here yet."), noexit=True)
			return

		for it in items:
			self.add_tivio_video(it)

	# ##################################################################################################################
	# Tournaments -> fights in a tournament
	# ##################################################################################################################

	def _tournament_items(self):
		try:
			return self.oktagontv.get_tournaments() or []
		except LoginException:
			raise
		except Exception as e:
			self.log_error("OKTAGON tournaments error: %s" % error_text(e))
			return []

	def _add_tournament_items(self, items):
		for it in items:
			info_labels = {'plot': _strip_html(it.get('plot') or ''), 'title': it['title']}
			self.add_dir(it['title'], it.get('img'), info_labels, cmd=self.list_tag_videos, tag_id=it['id'])

	def list_tournaments(self):
		items = self._tournament_items()

		if not items:
			# fallback: tournaments from the public catalogue (only the upcoming ones)
			self.log_info("Falling back to banners for tournaments")
			return self.list_events()

		groups = _group_tournaments(items)

		# if only one group came out, an intermediate step makes no sense
		if len(groups) < 2:
			self._add_tournament_items(sorted(items, key=_tournament_sort_key))
			return

		self.add_dir(self._("All tournaments"), cmd=self.list_tournament_group)
		for key, name, group_items in groups:
			title = '%s (%d)' % (name or self._("Other"), len(group_items))
			self.add_dir(title, cmd=self.list_tournament_group, group=key)

	# ##################################################################################################################

	def list_tournament_group(self, group=None):
		items = self._tournament_items()

		if group:
			selected = []
			for key, name, group_items in _group_tournaments(items):
				if key == group:
					selected = group_items
					break
			items = selected
		else:
			items = sorted(items, key=_tournament_sort_key)

		if not items:
			self.show_info(self._("Nothing here yet."), noexit=True)
			return

		self._add_tournament_items(items)

	# ##################################################################################################################

	def list_events(self):
		try:
			items = self.api.get_banners(types=['STREAM'])
		except LoginException:
			raise
		except Exception as e:
			self.log_error("OKTAGON events error: %s" % error_text(e))
			self.show_error(self._("Failed to load catalog from OKTAGON."))
			return

		events = [it for it in items if it.get('event_tag_id')]
		if not events:
			self.show_info(self._("Nothing here yet."), noexit=True)
			return

		for it in events:
			info_labels = {'plot': _strip_html(it.get('plot') or ''), 'title': it['title']}
			self.add_dir(self._partner_title(it, it['title']), it.get('img'), info_labels, cmd=self.list_tag_videos,
			             tag_id=it['event_tag_id'])

	# ##################################################################################################################

	def list_tag_videos(self, tag_id):
		items = self.oktagontv.get_videos_by_tag(tag_id)
		if not items:
			self.show_info(self._("Nothing here yet."), noexit=True)
			return

		for it in items:
			self.add_tivio_video(it)

	# ##################################################################################################################
	# Shows -> episodes
	# ##################################################################################################################

	def list_shows(self):
		try:
			shows = self.oktagontv.get_shows()
		except LoginException:
			raise
		except Exception as e:
			self.log_error("OKTAGON shows error: %s" % error_text(e))
			self.show_error(self._("Failed to load catalog from OKTAGON."))
			return

		if not shows:
			self.show_info(self._("Nothing here yet."), noexit=True)
			return

		for s in shows:
			info_labels = {'plot': _strip_html(s.get('plot') or ''), 'title': s['title']}
			self.add_dir(s['title'], s.get('img'), info_labels, cmd=self.list_tag_videos, tag_id=s['id'])

	# ##################################################################################################################

	def add_tivio_video(self, it):
		# item directly from Tivio (fight / episode) - played via getSourceUrl
		title = it['title']
		if it.get('playable') == 0:
			title += _I(' *')

		info_labels = {'plot': _strip_html(it.get('plot') or ''), 'title': it['title']}
		if it.get('duration'):
			info_labels['duration'] = it['duration']
		if it.get('year'):
			info_labels['year'] = it['year']

		item = {
			'title': it['title'],
			'type': 'VIDEO',
			'video_source_type': 'TIVIO',
			'video_source': it['id'],
		}
		self.add_video(title, it.get('img'), info_labels, cmd=self.resolve_item, item=item)

	# ##################################################################################################################

	def list_catalog(self, kind):
		# BUNDLE/PASS are taken together as packages (both types are returned by /banners, see oktagon_api.py)
		types = ['BUNDLE', 'PASS'] if kind == 'BUNDLE' else [kind]
		try:
			items = self.api.get_banners(types=types)
		except LoginException:
			raise
		except Exception as e:
			self.log_error("OKTAGON catalog error: %s" % error_text(e))
			self.show_error(self._("Failed to load catalog from OKTAGON."))
			return

		if not items:
			self.show_info(self._("Nothing here yet."), noexit=True)
			return

		for it in items:
			self.add_catalog_item(it)

	# ##################################################################################################################

	def add_catalog_item(self, it):
		title = it['title']
		if it.get('subtitle'):
			title = title + '  ' + _I(it['subtitle'])

		info_labels = {
			'plot': _strip_html(it.get('plot') or ''),
			'title': it['title'],
		}

		# PASS/BUNDLE aren't playable video - info only
		if it['type'] in ('BUNDLE', 'PASS') or not it.get('video_source'):
			self.add_video(title, it.get('img'), info_labels, download=False, cmd=self.noop)
			return

		self.add_video(self._partner_title(it, title), it.get('img'), info_labels, cmd=self.resolve_item, item=it)

	# ##################################################################################################################

	def _partner_title(self, item, title):
		# marks an item that OKTAGON redirects to a partner service in the viewer's country
		rule = self.api.redirect_rule(item)
		if rule:
			return to_text(title) + u'  ' + _I(u'[' + to_text(rule['title']) + u']')
		return title

	# ##################################################################################################################

	def _unavailable(self, item, msg):
		# Playback from OKTAGON failed. If OKTAGON redirects this item to a partner service in the
		# viewer's country, say so and open the partner's addon (search for the title) instead of
		# showing a generic error.
		rule = self.api.redirect_rule(item)
		if not rule:
			self.show_error(msg)
			return False

		self.log_info("Redirected by OKTAGON to %s in country %s" % (to_text(rule['title']), self.api.get_country()))
		self.show_info(to_text(self._("In your country this broadcast is available only on %s. It can't be bought or played on OKTAGON.tv here.")) % to_text(rule['title']), noexit=True)

		url = (rule.get('url') or '').lower()
		for host, addon_id in PARTNER_ADDONS:
			if host in url:
				try:
					self.call_another_addon(addon_id, item['title'])
				except Exception as e:
					self.log_error("Failed to open %s: %s" % (addon_id, error_text(e)))
				break
		return False

	# ##################################################################################################################

	def noop(self):
		self.show_info(self._("This item is not directly playable (package/subscription)."), noexit=True)

	# ##################################################################################################################

	def resolve_item(self, item):
		video_source = item.get('video_source')
		if not video_source:
			return

		vst = item.get('video_source_type')

		# Some promo videos are hosted on YouTube - played via the plugin.video.yt addon
		if vst == 'YOUTUBE':
			yt_url = 'https://www.youtube.com/watch?v=' + video_source
			self.call_another_addon('plugin.video.yt', {'url': yt_url, 'title': item['title']}, 'resolve')
			return

		if vst != 'TIVIO':
			self.show_error(to_text(self._("Unsupported video source: %s")) % to_text(vst))
			return

		# A live broadcast doesn't exist on the Tivio CDN before its start - the manifest returns HTTP 500.
		# No point trying, better say right away when the broadcast starts.
		start_ts = _start_timestamp(item)
		if start_ts and start_ts > time() + 60:
			self.show_info(self._("The broadcast hasn't started yet. It starts at %s.") % strftime('%d.%m.%Y %H:%M', localtime(start_ts)), noexit=True)
			return

		# STREAM = live event, VIDEO = recording. The Tivio documentType is "video" in both cases
		# (verified on a live broadcast on 1.8.2026 and on recordings).
		video_type = 'video'
		live = item.get('type') == 'STREAM'

		# For live events Tivio returns a new source (sessionId) every time and sometimes one
		# that isn't broadcasting yet (manifest = HTTP 500). So for live it is tried several times.
		attempts = 3 if live else 1
		tried = []

		# For live broadcasts HLS is requested (the order of capabilities decides) - a DASH
		# manifest can only be played as Tivio sent it, while from an HLS master playlist
		# a specific quality and the Czech audio track can be selected via the proxy.
		protocol = 'hls' if live else None

		for attempt in range(attempts):
			try:
				info = self.oktagontv.get_video_source_info(video_source, video_type, protocol) or {}
			except LoginException:
				raise
			except Exception as e:
				msg = error_text(e)
				self.log_error("getSourceUrl failed: %s" % msg)
				# e.g. a future event (no stream yet), or a missing subscription/PPV
				return self._unavailable(item, msg or self._("This content is not available (subscription/PPV needed)."))

			url = info.get('url')
			self.log_info("OKTAGON stream URL (%d/%d): %s" % (attempt + 1, attempts, safe_url(url)))

			if not url or url in tried:
				# the same source that didn't work a moment ago - no need to retry
				continue

			tried.append(url)

			# A finished event comes back with ?start=...&end=... - that is a replay of the whole
			# broadcast (VOD playlist with ENDLIST), not a live stream. With start= removed the server
			# returns only a short live window with broken variant URIs and the player ends on EOF.
			replay = live and _is_replay_url(url)

			if live and not replay:
				# The ?start= parameter is a timeshift from the start of the broadcast - the player
				# got non-monotonic timestamps from it (blocking, audio dropouts).
				# Without it the stream goes from the live edge. pairingId must stay.
				url = _live_edge_url(url)

				if not self._manifest_available(url):
					continue

				ret = self.add_live_streams(url, info.get('sourceHistory') or [], item['title'])
			else:
				if replay:
					self.log_info("Finished event - playing the replay as VOD")
				try:
					ret = self.resolve_streams(url, item['title'])
				except Exception as e:
					self.log_error("Failed to load stream manifest: %s" % error_text(e))
					ret = False

			if ret:
				return ret

		return self._unavailable(item, self._("Stream is not available - the broadcast probably hasn't started yet."))

	# ##################################################################################################################

	def _manifest_available(self, url):
		# quick check whether the source is really broadcasting (a dead one returns HTTP 500)
		try:
			response = self.oktagontv.client.req_session.get(url, timeout=10, stream=True)
			status = response.status_code
			response.close()
		except Exception as e:
			self.log_error("Manifest check failed: %s" % error_text(e))
			return False

		if status != 200:
			self.log_error("Manifest not available (HTTP %d): %s" % (status, safe_url(url)))
			return False

		return True

	# ##################################################################################################################

	def add_live_streams(self, url, source_history, title):
		# 1) via the proxy - the master playlist is filtered to the selected quality (+ Czech track)
		proxy_ok = False
		try:
			proxy_ok = self.resolve_streams(url, title, True)
		except Exception as e:
			self.log_error("Failed to load stream manifest: %s" % error_text(e))

		# 2) the manifest directly - if the proxy fails, there is still something to play
		self.add_play(to_text(title) + u'  ' + to_text(self._("(direct stream)")),
		              '%s/direct/%s.m3u8' % (self.http_endpoint, self.stream_keys.put({'url': url})),
		              info_labels={'quality': 'auto'}, live=True)

		# sourceHistory (the same stream without sessionId) isn't added to the list:
		# the master playlist returns HTTP 200, but the CDN refuses the segments without a session
		# and the player ends immediately on EOF (verified on a live broadcast on 1.8.2026).
		for source_url in source_history or []:
			self.log_debug("Ignoring session-less live source (segments return 401): %s" % safe_url(source_url))

		self.log_info("Live streams added, proxy variants: %s" % ('yes' if proxy_ok else 'no'))
		return True

	# ##################################################################################################################

	def get_hls_info(self, stream_key):
		stream_key = self.stream_keys.get(stream_key)
		if not stream_key:
			return None
		return {'url': stream_key['url'], 'bandwidth': stream_key['bandwidth']}

	def get_dash_info(self, stream_key):
		stream_key = self.stream_keys.get(stream_key)
		if not stream_key:
			return None
		return {'url': stream_key['url'], 'bandwidth': stream_key['bandwidth']}

	# ##################################################################################################################

	def resolve_streams(self, manifest_url, title='', live=False):
		if not manifest_url:
			return False

		if '.m3u8' in manifest_url:
			streams = self._get_streams(self.get_hls_streams, manifest_url)
			if not streams:
				return False
			for s in streams:
				stream_key = {'url': s['playlist_url'], 'bandwidth': s['bandwidth']}
				url = stream_key_to_hls_url(self.http_endpoint, self.stream_keys.put(stream_key))
				info_labels = {'bandwidth': int(s['bandwidth'])}
				height = _resolution_height(s.get('resolution'))
				if height:
					info_labels['quality'] = height + 'p'
				self.add_play(title, url, info_labels=info_labels, live=live)
		else:
			streams = self._get_streams(self.get_dash_streams, manifest_url)
			if not streams:
				return False

			for s in streams:
				url = stream_key_to_dash_url(self.http_endpoint, self.stream_keys.put({'url': s['playlist_url'], 'bandwidth': s['bandwidth']}))
				info_labels = {'bandwidth': int(s['bandwidth']), 'quality': (s['height'] + 'p') if s.get('height') else '720p'}
				self.add_play(title, url, info_labels=info_labels, live=live)

		return True

	# ##################################################################################################################

	def _get_streams(self, get_streams, manifest_url):
		# Variants from the manifest limited by the max_bitrate setting. If the filter drops all
		# of them (e.g. a 2 Mbit/s limit and the lowest quality has more), at least the lowest
		# variant is returned - otherwise playback would end with "stream is not available".
		max_bitrate = self.get_setting('max_bitrate')
		streams = get_streams(manifest_url, self.oktagontv.client.req_session, max_bitrate=max_bitrate)

		if not streams and max_bitrate and int(max_bitrate) > 0:
			streams = get_streams(manifest_url, self.oktagontv.client.req_session)
			if streams:
				# the list is sorted from the highest bitrate -> the last one is the lowest
				streams = streams[-1:]
				self.log_info("No stream variant under %s Mbit/s - falling back to the lowest one (%s bps)" % (max_bitrate, streams[0].get('bandwidth')))

		return streams


# ##################################################################################################################
# Helpers for live broadcasts
# ##################################################################################################################

def _live_edge_url(url):
	"""
	Cuts the start= parameter (timeshift from the start of the broadcast) from the manifest URL.
	The other parameters (e.g. pairingId) must stay, otherwise the CDN returns 401.
	"""
	if not url or '?' not in url:
		return url

	base, _, query = url.partition('?')
	keep = [p for p in query.split('&') if p and not p.startswith('start=')]
	return base + ('?' + '&'.join(keep) if keep else '')


def _is_replay_url(url):
	"""True when the manifest URL of a live source carries an end= parameter, i.e. the event is over."""
	query = (url or '').partition('?')[2]
	return any(p.startswith('end=') for p in query.split('&'))


def _resolution_height(resolution):
	# "1920x1080" -> "1080"
	m = re.search(r'x(\d+)', resolution or '')
	return m.group(1) if m else None


# ##################################################################################################################
# Grouping of tournaments into series (OKTAGON, PML, THE RING, ...) - in Tivio they are all
# in one list, on the receiver it is clearer to have them in separate folders.
# ##################################################################################################################

OTHER_GROUP_KEY = '__other__'


def _series_name(title):
	# series name = the part of the name before the first digit ("OKTAGON 45: Štvanice" -> "OKTAGON")
	title = (title or '').strip()
	name = re.split(r'\d', title, 1)[0]
	name = name.strip(u' :-\u2013,.')  # also the en dash - unicode literal because of py2
	return name or title


def _tournament_number(title):
	m = re.search(r'\d+', title or '')
	try:
		return int(m.group(0)) if m else -1
	except Exception:
		return -1


def _tournament_sort_key(item):
	title = item.get('title') or ''
	return (-_tournament_number(title), title.upper())


def _group_tournaments(items):
	"""
	Returns a list of triples (key, display name or None, items).
	The key is passed as a command parameter, so it must be a stable string.
	"""
	prelim = {}
	display = {}
	for it in items:
		name = _series_name(it.get('title') or '')
		key = name.upper()
		if key not in prelim:
			prelim[key] = []
			display[key] = name
		prelim[key].append(it)

	# "THE RING PRAHA" belongs under "THE RING" - longer names are merged under the shorter ones
	keys = sorted(prelim.keys(), key=lambda k: (len(k), k))
	groups = {}
	group_display = {}
	for k in keys:
		target = k
		for base in keys:
			if base != k and len(base) < len(k) and k.startswith(base + ' '):
				target = base
				break
		if target not in groups:
			groups[target] = []
			group_display[target] = display[target]
		groups[target].extend(prelim[k])

	ret = []
	singles = []
	for k in groups:
		if len(groups[k]) < 2:
			singles.extend(groups[k])
		else:
			ret.append((k, group_display[k], sorted(groups[k], key=_tournament_sort_key)))

	ret.sort(key=lambda g: (-len(g[2]), g[0]))

	if singles:
		ret.append((OTHER_GROUP_KEY, None, sorted(singles, key=_tournament_sort_key)))

	return ret

# ##################################################################################################################

def _start_timestamp(item):
	# event start from the OKTAGON catalogue (e.g. "2026-08-01T15:40:00.000Z") as a UTC timestamp
	start_date = item.get('start_date')
	if not start_date:
		return None

	try:
		return iso8601_to_timestamp(start_date, True)
	except Exception:
		return None

# ##################################################################################################################

def _strip_html(text):
	# descriptions from the OKTAGON API are HTML - the framework cleaner is used (handles entities and <br> too)
	if not text:
		return ''
	try:
		return clean_html(text).strip()
	except Exception:
		return text
