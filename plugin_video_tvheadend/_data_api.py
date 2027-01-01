# -*- coding: utf-8 -*-
from __future__ import absolute_import, unicode_literals


class TvhDataApiMixin(object):
	"""Data accessors for the Tvheadend class: channels/tags/EPG-now/DVR.
	Delegates to api_get/api_get_all (core) and the HTSP mixin methods via MRO;
	uses the cache self._channels_cache of this client instance (created in core)."""

	def get_tags(self):
		if self.is_htsp_mode():
			# HTSP: tags from the metadata (tagAdd). uuid = str(tagId), so that
			# get_channels_by_tag can filter by channel.tags.
			# tagIndex = order on the server (same sorting as the HTTP API).
			data = self._htsp_meta_best()
			out = []
			for t in data.get('tags', []):
				tid = t.get('tagId')
				if tid is None:
					continue
				out.append({
					'uuid': str(tid),
					'name': t.get('tagName') or str(tid),
					'index': t.get('tagIndex', 999999),
				})
			return out
		return self.api_get_all('api/channeltag/grid', {'start': 0}, page_limit=200)

	def get_channels(self, force=False):
		"""Returns the channel list. The result is cached for 60 seconds."""
		if not force and self._channels_cache is not None:
			cached = self._channels_cache.get('channels')
			if cached is not None:
				return cached
		if self.is_htsp_mode():
			result = self._htsp_channels_mapped()
		else:
			result = self.api_get_all('api/channel/grid', {'start': 0}, page_limit=1000)
		if self._channels_cache is not None:
			self._channels_cache.put('channels', result)
		return result

	def invalidate_channels_cache(self):
		"""Clears the channel cache.

		In HTSP mode the channels come from the HTSP metadata, which has its own
		cache (10 min). Previously only the 60 s HTTP cache was invalidated, so
		"Invalidate TVH channel cache" / a full refresh in HTSP mode got the old
		list again without the channel just added. Now the HTSP caches are
		invalidated too (the data stays as a fallback in case the connection is
		refused - see htsp_fetch_metadata)."""
		if self._channels_cache is not None:
			self._channels_cache.invalidate('channels')
		for attr in ('_htsp_meta_ts', '_htsp_meta_epg_ts'):
			if hasattr(self, attr):
				try:
					setattr(self, attr, 0)
				except Exception:
					pass

	def get_channels_by_tag(self, tag_uuid):
		channels = self.get_channels()
		if not tag_uuid:
			return channels
		return [ch for ch in channels if tag_uuid in (ch.get('tags') or [])]

	# ------------------------------------------------------------------
	# Archive (finished recordings)
	#
	# A big archive (tens of thousands of recordings) can't be loaded into a receiver
	# as a whole - it runs out of memory. So every view asks the server only for what
	# it shows: the grid is paged, sorted and filtered on the server and returns only
	# the listed fields. In HTSP mode the same grid is called over HTSP (method "api").
	# ------------------------------------------------------------------
	DVR_FIELDS = ('uuid,disp_title,disp_subtitle,channelname,channel,channel_icon,start,start_real,'
	              'stop,stop_real,duration,filesize,url,genre,content_type,episode_disp')
	DVR_FIELDS_FULL = DVR_FIELDS + ',disp_description,disp_summary'
	DVR_BULK_MAX = 200000       # safety cap of the list for the genre sections
	DVR_INDEX_MAX = 300000

	def dvr_grid(self, fields, filters=None, start=0, limit=500, timeout=None):
		"""One page of finished recordings, newest first. -> (entries, total)"""
		import json as _json
		params = {'start': str(int(start)), 'limit': str(int(limit)), 'sort': 'start', 'dir': 'DESC', 'list': fields}
		if self.is_htsp_mode():
			if filters:
				params['filter'] = filters
			data = self.htsp_api('dvr/entry/grid_finished', params, timeout=timeout or 90)
		else:
			if filters:
				params['filter'] = _json.dumps(filters)
			data = self.api_get('api/dvr/entry/grid_finished', params, timeout_override=timeout)
		entries = data.get('entries') or []
		try:
			total = int(data.get('total'))
		except Exception:
			total = len(entries)
		return entries, total

	@staticmethod
	def _dvr_since_filter(days):
		import time as _t
		return {'type': 'numeric', 'comparison': 'gt', 'field': 'start', 'value': int(_t.time()) - int(days) * 86400}

	def _dvr_days_limit(self):
		try:
			return max(0, int(self.cp.get_setting('archive_days_limit') or 0))
		except Exception:
			return 0

	def get_dvr_finished(self):
		"""All finished recordings for the sections that sort them into genres (films,
		series, ...), newest first, not older than archive_days_limit and at most
		dvr_limit of them when it is set. Only the short fields are loaded (no
		descriptions), in big pages - tens of thousands of recordings fit into a receiver
		this way."""
		try:
			cap = int(self.cp.get_setting('dvr_limit') or 0)
		except Exception:
			cap = 0
		cap = min(cap if cap > 0 else self.DVR_BULK_MAX, self.DVR_BULK_MAX)
		days = self._dvr_days_limit()
		filters = [self._dvr_since_filter(days)] if days else None
		out = self._dvr_grid_all(self.DVR_FIELDS, filters, 10000, cap)
		self._log('[Tvheadend.dvr] list for the genre sections: %d recordings' % len(out))
		return out

	def _dvr_grid_all(self, fields, filters, page_size, cap):
		"""All pages of the grid, every recording once.

		When the account may see only a part of the recordings, the server still counts
		all of them in "total" and "start", only the page itself is filled up with the
		visible ones. So a page shorter than asked for is the last one ("total" would
		never be reached and the same recordings would be loaded again and again), and
		full pages can overlap."""
		out = []
		seen = set()
		start = 0
		while len(out) < cap:
			page, total = self.dvr_grid(fields, filters, start=start, limit=page_size, timeout=120)
			for e in page:
				uuid = e.get('uuid')
				if uuid:
					if uuid in seen:
						continue
					seen.add(uuid)
				out.append(e)
			start += len(page)
			if len(page) < page_size or start >= total:
				break
		return out[:cap]

	def get_dvr_index(self):
		"""Channel name and start of every recording (two short fields) - for the list
		of archive channels and their days. -> [{'channelname', 'start'}, ...]"""
		days = self._dvr_days_limit()
		filters = [self._dvr_since_filter(days)] if days else None
		return self._dvr_grid_all('channelname,start', filters, 20000, self.DVR_INDEX_MAX)

	@staticmethod
	def _re_exact(text):
		return '^' + ''.join(('\\' + c) if c in '.[]{}()*+?^$|\\' else c for c in text) + '$'

	def get_dvr_channel_day(self, channel_name, ts_from, ts_to):
		"""Recordings of one channel that started in <ts_from, ts_to)."""
		filters = [
			{'type': 'string', 'field': 'channelname', 'value': self._re_exact(channel_name)},
			{'type': 'numeric', 'comparison': 'gt', 'field': 'start', 'value': int(ts_from) - 1},
			{'type': 'numeric', 'comparison': 'lt', 'field': 'start', 'value': int(ts_to)},
		]
		entries, _ = self.dvr_grid(self.DVR_FIELDS_FULL, filters, limit=2000)
		# a server that ignores the filter returns everything - keep only what was asked for
		return [e for e in entries if (e.get('channelname') or '') == channel_name]

	_SEARCH_GROUPS = (u'a\xe1\xe4\xe0\xe2\xe3\xe5\u0105', u'c\u010d\u0107\xe7', u'd\u010f', u'e\xe9\u011b\xe8\xea\xeb\u0119',
		u'i\xed\xec\xee\xef', u'l\u013a\u013e\u0142', u'n\u0148\u0144\xf1', u'o\xf3\xf4\xf6\xf2\xf5\u0151\xf8',
		u'r\u0155\u0159', u's\u0161\u015b', u't\u0165\u0163', u'u\xfa\u016f\xfc\xf9\xfb\u0171', u'y\xfd\xff', u'z\u017e\u017a\u017c')

	@classmethod
	def _re_contains(cls, query):
		"""Regular expression for the server filter: the text anywhere in the field, letters
		without regard to diacritics (typing "c" finds "c" with any accent as well)."""
		by_char = {}
		for g in cls._SEARCH_GROUPS:
			alt = u'(' + u'|'.join(list(g) + [c.upper() for c in g if c.upper() != c]) + u')'
			for c in g:
				by_char[c] = alt
				by_char[c.upper()] = alt
		out = []
		for c in query.strip():
			if c in by_char:
				out.append(by_char[c])
			elif ord(c) > 127 and c.lower() != c.upper():
				out.append(u'(%s|%s)' % (c.lower(), c.upper()))
			elif c in u'.[]{}()*+?^$|\\':
				out.append(u'\\' + c)
			else:
				out.append(c)
		return u''.join(out)

	def search_dvr(self, keyword, limit=400):
		"""Recordings whose title or subtitle contains the keyword - filtered by the server."""
		rx = self._re_contains(keyword)
		if not rx:
			return []
		seen = set()
		out = []
		for field in ('disp_title', 'disp_subtitle'):
			try:
				page, _ = self.dvr_grid(self.DVR_FIELDS_FULL, [{'type': 'string', 'field': field, 'value': rx}], limit=limit)
			except Exception:
				if field == 'disp_title':
					raise
				page = []
			for e in page:
				if e.get('uuid') not in seen:
					seen.add(e.get('uuid'))
					out.append(e)
		return out

	def get_dvr_count(self):
		"""Number of finished recordings (one short request)."""
		return self.dvr_grid('uuid', limit=1)[1]

	def get_dvr_by_uuids(self, uuids):
		"""Recordings by uuid (idnode/load in the grid form); unknown ones are left out."""
		import json as _json
		clean = [u for u in uuids if u and len(u) == 32 and all(c in '0123456789abcdefABCDEF' for c in u)]
		out = []
		for i in range(0, len(clean), 40):
			chunk = clean[i:i + 40]
			if self.is_htsp_mode():
				data = self.htsp_api('idnode/load', {'uuid': chunk, 'grid': '1', 'list': self.DVR_FIELDS_FULL})
			else:
				data = self.api_get('api/idnode/load', {'uuid': _json.dumps(chunk), 'grid': '1', 'list': self.DVR_FIELDS_FULL})
			out.extend(e for e in (data.get('entries') or []) if e.get('uuid') and e.get('url'))
		return out

	def _htsp_epg_now(self, limit):
		"""Running programmes by the grid over HTSP. The grid uses channel uuids, the HTSP
		channels have numeric ids - channelIdStr is the uuid of the channel."""
		ids = {}
		names = {}
		for ch in self.htsp_fetch_metadata(with_epg=False).get('channels', []):
			cid = ch.get('channelId')
			if cid is None:
				continue
			if ch.get('channelIdStr'):
				ids[ch['channelIdStr']] = str(cid)
			names[ch.get('channelName')] = str(cid)
		out = {}
		for e in self.htsp_api('epg/events/grid', {'mode': 'now', 'limit': int(limit)}).get('entries') or []:
			# older servers don't send channelIdStr
			cid = ids.get(e.get('channelUuid')) or names.get(e.get('channelName'))
			if cid:
				out[cid] = {
					'channelUuid': cid,
					'start': int(e.get('start') or 0), 'stop': int(e.get('stop') or 0),
					'title': e.get('title') or '',
					'description': e.get('description') or e.get('summary') or '',
				}
		return out

	def get_epg_now(self, limit=5000):
		"""Returns a dict {channelUuid: event} of the currently running programmes."""
		if self.is_htsp_mode():
			# HTSP: find the currently running event for every channel (start<=now<stop)
			import time as _t
			now = int(_t.time())
			data = getattr(self, '_htsp_meta_epg', None)
			if data is None or not data.get('events') or (now - getattr(self, '_htsp_meta_epg_ts', 0)) > 600:
				# the whole EPG is not in the cache: one request for the running programmes only
				# (the whole EPG takes tens of seconds with hundreds of channels)
				try:
					return self._htsp_epg_now(limit)
				except Exception as e:
					self._log('[Tvheadend.htsp] running programmes not loaded: %s' % e)
					return {}
			out = {}
			for e in data.get('events', []):
				cid = e.get('channelId')
				if cid is None:
					continue
				start = int(e.get('start') or 0)
				stop = int(e.get('stop') or 0)
				if start <= now < stop:
					out[str(cid)] = {
						'channelUuid': str(cid),
						'start': start, 'stop': stop,
						'title': e.get('title') or '',
						'description': e.get('description') or e.get('summary') or '',
					}
			try:
				self._log('[Tvheadend.htsp] get_epg_now: events=%d, now-match=%d' % (
					len(data.get('events') or []), len(out)))
			except Exception:
				pass
			return out
		try:
			data = self.api_get("api/epg/events/grid", params={"mode": "now", "limit": int(limit)})
		except Exception:
			return {}
		out = {}
		for e in (data.get("entries") or []):
			ch = e.get("channelUuid")
			if ch:
				out[ch] = e
		return out

	def get_channel_name_by_service_uuid(self, service_uuid):
		if not service_uuid:
			return None
		try:
			for ch in self.get_channels():
				if service_uuid in (ch.get('services') or []):
					return ch.get('name') or None
		except Exception:
			pass
		return None
