# -*- coding: utf-8 -*-
from __future__ import absolute_import, unicode_literals


class TvhHtspApiMixin(object):
	"""HTSP mode API for the Tvheadend class: mode detection, metadata fetch
	(channels/tags/EPG/DVR) via the HTSP protocol and mapping to the internal structures.
	All imports are local in the methods; depends on self._log (core Tvheadend)
	and self.cp via MRO."""

	def is_htsp_mode(self):
		"""True when the HTSP connection mode is selected in the settings."""
		try:
			return (self.cp.get_setting('connection_mode') or 'http').strip() == 'htsp'
		except Exception:
			return False

	def _htsp_host(self):
		"""Hostname for HTSP (without the http:// prefix and port)."""
		host = (self.cp.get_setting('host') or '').strip()
		if '://' in host:
			try:
				from urllib.parse import urlparse
			except ImportError:
				from urlparse import urlparse
			host = urlparse(host).hostname or host
		return host

	def _htsp_params(self):
		host = self._htsp_host()
		port = int(self.cp.get_setting('htsp_port') or 9982)
		user = (self.cp.get_setting('username') or '').strip()
		pwd = (self.cp.get_setting('password') or '')
		return host, port, user, pwd

	# ------------------------------------------------------------------
	# state "the server refuses connections because of the limit"
	# ------------------------------------------------------------------
	# When the Access entry -> "Limit connections" is exceeded, Tvheadend refuses
	# EVERY further connection of the user, even a metadata-only HTSP one (verified
	# in tcp_connection_launch: the check applies to every new connection, not only
	# streaming ones). Typically happens when a live channel runs in the background.
	# It is not a server outage and must not be evaluated as one.
	_CONNLIMIT_COOLDOWN = 300   # 5 minutes

	def _note_connlimit(self, exc):
		"""Records that the server just refused a connection because of the limit."""
		import time as _t
		now = _t.time()
		prev = getattr(self, '_htsp_connlimit_ts', 0)
		self._htsp_connlimit_ts = now
		self._htsp_connlimit_msg = str(exc)
		# log once per cooldown, not on every attempt - otherwise the watchdog would
		# fill the log with the same message every 5 minutes.
		if not prev or (now - prev) > self._CONNLIMIT_COOLDOWN:
			try:
				self.cp.log_info('[Tvheadend] concurrent connection limit on the server '
				                 '- the server is OK, only busy; '
				                 'metadata are taken from the cache')
			except Exception:
				pass

	def _clear_connlimit(self):
		"""The connection went through - clear the flag."""
		if getattr(self, '_htsp_connlimit_ts', 0):
			self._htsp_connlimit_ts = 0
			self._htsp_connlimit_msg = ''
			try:
				self.cp.log_info('[Tvheadend] connection limit gone, HTSP works again')
			except Exception:
				pass

	def htsp_connlimit_active(self):
		"""True when the server recently refused a connection because of the limit. The
		caller should treat it as "the server runs, but is busy", not as an outage."""
		import time as _t
		ts = getattr(self, '_htsp_connlimit_ts', 0)
		return bool(ts) and (_t.time() - ts) < self._CONNLIMIT_COOLDOWN

	def htsp_fetch_metadata(self, with_epg=True, force=False, ttl=None,
	                        channels_only=False):
		"""Loads the HTSP metadata with a cache. Separate caches for with_epg and without,
		because a fetch without EPG returns 0 events and must not 'shadow' the EPG fetch.
		The EPG fetch is expensive, so it has a longer TTL. Always fetches the whole DVR.
		channels_only=True: fast path - channels+tags only (for the stream URL), stored
		in the non-EPG cache."""
		import time as _t
		now = _t.time()
		# two caches by with_epg. Long TTL = fewer HTSP connects (previously it
		# connected on every operation and the server got flooded).
		if with_epg:
			cache_attr, ts_attr, def_ttl = '_htsp_meta_epg', '_htsp_meta_epg_ts', 600
		else:
			cache_attr, ts_attr, def_ttl = '_htsp_meta', '_htsp_meta_ts', 600
		if ttl is None:
			ttl = def_ttl
		cached = getattr(self, cache_attr, None)
		cached_ts = getattr(self, ts_attr, 0)
		if not force and cached is not None and (now - cached_ts) < ttl:
			return cached
		# lock: when a fetch already runs (e.g. a prefetch in the background), wait
		# for it instead of starting a second parallel fetch (two EPG buffers = server
		# load). After taking the lock re-check the cache - the other fetch may have
		# filled it meanwhile.
		lock = getattr(self, '_htsp_fetch_lock', None)
		if lock is not None:
			lock.acquire()
		try:
			now = _t.time()
			cached = getattr(self, cache_attr, None)
			cached_ts = getattr(self, ts_attr, 0)
			if not force and cached is not None and (now - cached_ts) < ttl:
				return cached
			from . import htsp as _htsp
			host, port, user, pwd = self._htsp_params()
			client = _htsp.HTSPClient(host, port, user, pwd, cp=self.cp)
			try:
				client.connect()
			except _htsp.HTSPConnectionLimit as e:
				# the server refused the connection because of the concurrent connection
				# limit (typically a live stream of the same user runs). The server IS fine,
				# only busy - this must not be reported as an outage. Return the last good
				# cache REGARDLESS of its age, so the archive, EPG and channel list stay
				# usable.
				self._note_connlimit(e)
				stale = getattr(self, cache_attr, None)
				if stale is None and cache_attr == '_htsp_meta':
					# the non-EPG cache is empty, but the full EPG cache has channels and
					# tags - enough for the stream URL
					stale = getattr(self, '_htsp_meta_epg', None)
				if stale is not None:
					self._log('connection limit - using the last known cache '
					          '(age %d s)' % int(now - getattr(self, ts_attr, now)))
					return stale
				raise
			try:
				# epg_max_days=2: limit the EPG to ~2 days (faster fetch + less RAM)
				# the EPG is read separately below, without the DVR log of the server
				data = client.fetch_metadata(with_epg=False, channels_only=channels_only)
			finally:
				client.close()
			if with_epg:
				client = _htsp.HTSPClient(host, port, user, pwd, cp=self.cp)
				try:
					client.connect()
					data['events'] = client.fetch_events(
						[c['channelId'] for c in data.get('channels', []) if c.get('channelId') is not None],
						max_days=2, cancelled=lambda: getattr(self.cp, 'closed', False))
					data['_sync_done'] = not getattr(self.cp, 'closed', False)
				except _htsp.HTSPConnectionLimit as e:
					self._note_connlimit(e)
					data['_sync_done'] = False
				finally:
					client.close()
			self._clear_connlimit()
			tagmap = {}
			for t in data.get('tags', []):
				tid = t.get('tagId')
				if tid is not None:
					tagmap[tid] = t.get('tagName') or str(tid)
			data['_tagmap'] = tagmap
			# EPG fetch: when incomplete (0 events, or the sync didn't finish = the
			# server didn't manage to send the whole EPG), DON'T cache for long - let
			# it try again. Otherwise an incomplete EPG would be fixed for the whole
			# TTL and most channels would have no "now" programme.
			incomplete_epg = with_epg and (
				not data.get('events') or not data.get('_sync_done'))
			if incomplete_epg:
				self._log('EPG fetch incomplete (events=%d, sync=%r) - short cache only' % (
					len(data.get('events') or []), data.get('_sync_done')))
				setattr(self, cache_attr, data)
				setattr(self, ts_attr, now - ttl + 15)  # valid for 15s only
			elif channels_only:
				# fast fetch of channels only (without DVR) - the channels are valid, but
				# the DVR is missing, so cache only briefly (60s) so a full fetch (with
				# DVR for the archive) can run soon
				setattr(self, cache_attr, data)
				setattr(self, ts_attr, now - ttl + 60)
			else:
				setattr(self, cache_attr, data)
				setattr(self, ts_attr, now)
			return data
		finally:
			if lock is not None:
				try:
					lock.release()
				except Exception:
					pass

	def htsp_api(self, path, args=None, timeout=60):
		"""One call of the JSON API over a short HTSP connection (see HTSPClient.api)."""
		from . import htsp as _htsp
		host, port, user, pwd = self._htsp_params()
		client = _htsp.HTSPClient(host, port, user, pwd, cp=self.cp)
		try:
			client.connect()
		except _htsp.HTSPConnectionLimit as e:
			self._note_connlimit(e)
			raise
		try:
			data = client.api(path, args, timeout=timeout)
		finally:
			client.close()
		self._clear_connlimit()
		return data

	def _htsp_meta_best(self):
		"""Channels and tags: from a fresh EPG cache when there is one, otherwise by the
		fast fetch without EPG."""
		import time as _t
		now = _t.time()
		epg = getattr(self, '_htsp_meta_epg', None)
		epg_ts = getattr(self, '_htsp_meta_epg_ts', 0)
		if epg is not None and (now - epg_ts) < 600 and epg.get('channels'):
			return epg
		return self.htsp_fetch_metadata(with_epg=False)

	def _htsp_channels_mapped(self):
		"""HTSP channels in the same format as HTTP api/channel/grid.
		For streaming the channels are enough - without a full cache the FAST
		channels_only fetch is used (doesn't wait for the 30s DVR dump). This fixes
		the slow channel start after a GUI reboot."""
		import time as _t
		now = _t.time()
		# 1) full EPG cache (has channels+tags+DVR+EPG)
		epg = getattr(self, '_htsp_meta_epg', None)
		epg_ts = getattr(self, '_htsp_meta_epg_ts', 0)
		if epg is not None and (now - epg_ts) < 600 and epg.get('channels'):
			data = epg
		else:
			# 2) non-EPG cache (channels+tags, possibly DVR)
			meta = getattr(self, '_htsp_meta', None)
			meta_ts = getattr(self, '_htsp_meta_ts', 0)
			if meta is not None and (now - meta_ts) < 600 and meta.get('channels'):
				data = meta
			else:
				# 3) nothing in the cache -> FAST fetch of channels only (without the DVR/EPG dump)
				data = self.htsp_fetch_metadata(with_epg=False, channels_only=True)
		out = []
		for ch in data.get('channels', []):
			cid = ch.get('channelId')
			if cid is None:
				continue
			tag_ids = ch.get('tags') or []
			# store tagIds as strings (same as the get_tags uuid) - so that
			# get_channels_by_tag(cat_id) filters correctly
			tag_uuids = [str(t) for t in tag_ids] if isinstance(tag_ids, list) else []
			out.append({
				'uuid': str(cid),
				'name': ch.get('channelName') or str(cid),
				'number': ch.get('channelNumber') or 0,
				'icon_public_url': ch.get('channelIcon') or '',
				'tags': tag_uuids,
				'services': ch.get('services') or [],
				'enabled': True,
			})
		return out

	def _htsp_dvr_mapped(self):
		"""HTSP completed DVR recordings in the same format as the HTTP grid_finished."""
		data = self._htsp_meta_best()
		raw = data.get('dvr') or []
		try:
			from collections import Counter
			states = Counter(x.get('state') for x in raw)
			self._log('[Tvheadend.htsp] DVR mapping: raw=%d, state=%r' % (
				len(raw), dict(states)))
		except Exception:
			pass
		# map channelId -> channelIcon (for the picon in the archive)
		chan_icon = {}
		for ch in data.get('channels', []):
			cid = ch.get('channelId')
			if cid is not None:
				chan_icon[cid] = ch.get('channelIcon') or ''
		out = []
		skipped_state = 0
		for d in data.get('dvr', []):
			# completed recordings: state 'completed' or has a file+size
			st = d.get('state')
			if st != 'completed':
				# fallback: some servers/versions have another state string
				if not (d.get('dataSize') and d.get('idStr')):
					skipped_state += 1
					continue
			did = d.get('id')
			if did is None:
				continue
			# fileOpen /dvrfile/ wants the hex idStr (not the numeric id!)
			id_str = d.get('idStr') or str(did)
			start = d.get('start') or 0
			stop = d.get('stop') or 0
			ch_id = d.get('channel')
			# picon: directly from the DVR or looked up via the channel's channelId
			icon = d.get('channelIcon') or chan_icon.get(ch_id, '')
			out.append({
				'uuid': str(did),
				'disp_title': d.get('title') or '',
				'disp_subtitle': d.get('subtitle') or '',
				'disp_description': d.get('description') or d.get('summary') or '',
				'channelname': d.get('channelName') or '',
				'channel': str(ch_id or ''),
				'channel_icon': icon,
				'start': start,
				'stop': stop,
				'duration': max(0, int(stop) - int(start)) if (start and stop) else 0,
				'filesize': d.get('dataSize') or 0,
				'_htsp_dvr_id': did,
				'url': 'htsp_dvr:%s' % id_str,  # idStr (hex) for fileOpen
			})
		# newest first
		out.sort(key=lambda x: x.get('start', 0), reverse=True)
		try:
			self._log('[Tvheadend.htsp] DVR mapping: %d raw -> %d completed (skip_state=%d)' % (
				len(raw), len(out), skipped_state))
		except Exception:
			pass
		return out
