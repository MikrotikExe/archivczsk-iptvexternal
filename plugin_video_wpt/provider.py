# -*- coding: utf-8 -*-
from time import time, strftime, localtime

from tools_archivczsk.contentprovider.provider import CommonContentProvider
from tools_archivczsk.string_utils import _I, _C
from tools_archivczsk.http_handler.hls import stream_key_to_hls_url

import re
from .wpt_api import WPTApi, PAGE_SIZE


class WPTContentProvider(CommonContentProvider):
	def __init__(self):
		CommonContentProvider.__init__(self, 'WPT')
		self.api = WPTApi(self)

	# ##################################################################################################################

	def _call(self, fn, *args, **kwargs):
		# API call with a common error message - returns None on failure
		try:
			return fn(*args, **kwargs)
		except Exception as e:
			self.log_exception()
			self.show_error(self._("Failed to load data from worldpokertour.tv.") + '\n' + str(e))
			return None

	# ##################################################################################################################

	def root(self):
		self.add_search_dir()
		self.add_live_channel()
		self.add_dir(self._("TV programme"), cmd=self.list_epg)

		rows = self._call(self.api.get_rows)
		for row in rows or []:
			self.add_dir(row['title'], cmd=self.list_objects, parent_id=row['parent_id'], parent_type=row['parent_type'])

	# ##################################################################################################################
	# Live channel
	# ##################################################################################################################

	def add_live_channel(self):
		title = self._("Live channel")
		info_labels = {'title': title}
		img = None

		try:
			channel_id, video_id = self.api.get_live_ids()
			now = time()
			for ev in self.api.get_epg(channel_id):
				if ev['start'] <= now < ev['end']:
					info_labels['plot'] = '%s - %s\n%s\n\n%s' % (_hm(ev['start']), _hm(ev['end']), ev['title'], ev['plot'])
					img = ev['img']
					title += '  ' + _I(ev['title'])
					break
		except Exception:
			# the programme is only extra information - the channel is offered anyway
			self.log_exception()
			video_id = self.api.get_live_ids()[1]

		self.add_video(title, img, info_labels, download=False, cmd=self.resolve_video, video_id=video_id, video_title=self._("Live channel"), live=True)

	def list_epg(self):
		channel_id, video_id = self.api.get_live_ids()
		events = self._call(self.api.get_epg, channel_id)
		if events is None:
			return

		now = time()
		last_day = None
		count = 0
		for ev in events:
			if ev['end'] <= now:
				continue

			day = strftime('%d.%m.', localtime(ev['start']))
			title = '%s  %s' % (_hm(ev['start']), ev['title'])
			if day != last_day and last_day is not None:
				title = _C('grey', day) + ' ' + title
			last_day = day

			if ev['start'] <= now:
				title = _I(title)

			info_labels = {'title': ev['title'], 'plot': '%s %s - %s\n\n%s' % (day, _hm(ev['start']), _hm(ev['end']), ev['plot'])}
			# only live playback exists - every item starts the live channel
			self.add_video(title, ev['img'], info_labels, download=False, cmd=self.resolve_video, video_id=video_id, video_title=self._("Live channel"), live=True)
			count += 1

		if not count:
			self.show_info(self._("Nothing here yet."), noexit=True)

	# ##################################################################################################################
	# Archive
	# ##################################################################################################################

	def list_objects(self, parent_id, parent_type='collection', start=0):
		ret = self._call(self.api.list_objects, parent_id, parent_type, start)
		if ret is None:
			return

		items, total = ret
		if not items and start == 0:
			self.show_info(self._("Nothing here yet."), noexit=True)
			return

		self.add_items(items)

		if items and start + len(items) < total and len(items) >= PAGE_SIZE:
			self.add_next(cmd=self.list_objects, parent_id=parent_id, parent_type=parent_type, start=start + len(items))

	def search(self, keyword, search_id=None):
		items = self._call(self.api.search, keyword)
		if items is None:
			return

		if not items:
			self.show_info(self._("Nothing found."), noexit=True)
			return

		# folders first, then videos
		self.add_items([it for it in items if it['type'] != 'video'] + [it for it in items if it['type'] == 'video'])

	def add_items(self, items):
		for it in items:
			info_labels = {'title': it['title'], 'plot': it['plot']}
			if it['year']:
				info_labels['year'] = it['year']

			if it['type'] in ('collection', 'show'):
				title = it['title']
				if it['count']:
					title += '  ' + _C('grey', '(%d)' % it['count'])
				self.add_dir(title, it['img'], info_labels, cmd=self.list_objects, parent_id=it['id'], parent_type=it['type'])
				continue

			title = it['title']
			if it['season'] and it['episode'] and not re.search(r'S\d+\s*E\d+', title, re.IGNORECASE):
				title = 'S%02dE%02d - %s' % (it['season'], it['episode'], title)
			if it['locked']:
				title += _I(' *')
			if it['duration']:
				info_labels['duration'] = it['duration']

			self.add_video(title, it['img'], info_labels, cmd=self.resolve_video, video_id=it['id'], video_title=it['title'])

	# ##################################################################################################################
	# Playback
	# ##################################################################################################################

	def get_hls_info(self, stream_key):
		return {'url': stream_key['url'], 'bandwidth': stream_key['bandwidth']}

	def resolve_video(self, video_id, video_title='', live=False):
		urls = self._call(self.api.get_stream_urls, video_id)
		if urls is None:
			return

		hls_url = urls.get('hls')
		self.log_info("WPT video %s: hls=%s, mp4=%s" % (video_id, 'yes' if hls_url else 'no', 'yes' if urls.get('mp4') else 'no'))

		count = 0
		if hls_url:
			for s in self._get_streams(hls_url):
				stream_key = {'url': s['playlist_url'], 'bandwidth': s['bandwidth']}
				url = stream_key_to_hls_url(self.http_endpoint, stream_key)
				info_labels = {'bandwidth': int(s['bandwidth'])}
				m = re.search(r'x(\d+)', s.get('resolution') or '')
				if m:
					info_labels['quality'] = m.group(1) + 'p'
				self.add_play(video_title, url, info_labels=info_labels, live=live)
				count += 1

			if not count:
				# master playlist couldn't be parsed (e.g. it is directly a media playlist) - play the address as is
				self.add_play(video_title, hls_url, info_labels={'quality': 'auto'}, live=live)
				count += 1

		if not count and urls.get('mp4'):
			self.add_play(video_title, urls['mp4'], info_labels={'quality': 'mp4'}, live=live)
			count += 1

		if not count:
			self.show_error(self._("Stream is not available. The video may need a login or is not available in your country."))

	def _get_streams(self, manifest_url):
		# Variants limited by the max_bitrate setting. If the limit drops all of them, the lowest one is offered.
		max_bitrate = self.get_setting('max_bitrate')
		streams = self.get_hls_streams(manifest_url, self.api.req_session, max_bitrate=max_bitrate)

		if not streams and max_bitrate and int(max_bitrate) > 0:
			streams = self.get_hls_streams(manifest_url, self.api.req_session)
			if streams:
				streams = streams[-1:]

		# the same resolution is often offered in more bitrates - keep the best one of each
		seen = set()
		ret = []
		for s in streams or []:
			key = s.get('resolution') or s.get('bandwidth')
			if key in seen:
				continue
			seen.add(key)
			ret.append(s)
		return ret


# ##################################################################################################################

def _hm(ts):
	return strftime('%H:%M', localtime(ts))
