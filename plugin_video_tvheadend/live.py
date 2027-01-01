# -*- coding: utf-8 -*-
"""
LiveMixin - live broadcasting (TV + radio) and channel playback.

The mixin is attached to TvheadendContentProvider via inheritance; self.*
references are resolved at runtime.
Compatibility: Python 2.7 + Python 3.x
"""

from __future__ import absolute_import, unicode_literals, print_function

import base64

from tools_archivczsk.contentprovider.exception import AddonErrorException
from tools_archivczsk.string_utils import _I
from ._common import _norm_name, _tag_sort_key


class LiveMixin(object):
	def live_root(self):
		if not self._check_tvh_silent():
			# distinguish the states + a retry item on a transient failure
			_, reason, err = self.get_tvh_state()
			if reason == 'unreachable':
				self.add_dir(
					self._("⟳ TVH temporarily unreachable — tap to retry"),
					cmd=self.action_retry_tvh_root,
					info_labels={'title': self._("Retry TVH")})
				# hint -> skip the raw error (cleaner UI)
				hint = self._guess_tvh_error_hint(err)
				if hint:
					self.add_dir(hint,
					             cmd=self.settings_menu,
					             info_labels={'title': self._("Open settings")})
				else:
					# full multi-line error instead of err[:80] only
					self._render_tvh_error_lines(err)
			else:
				self.add_dir(
					self._("✗ Tvheadend server not configured. Open Settings to fill in host, username, password."),
					cmd=self.settings_menu,
					info_labels={'title': self._("TVH not configured")})
			return

		self.add_dir(self._("All"), cmd=self.live_channels, cat_id='')

		try:
			tags = self.tvh.get_tags()
		except Exception:
			# don't stay with a silent "All" only - invalidate the cache (get_tags failed
			# even though check_login was OK a moment ago) and offer a retry
			try:
				self._invalidate_tvh_login_cache()
			except Exception:
				pass
			self.add_dir(self._("⟳ Failed to load categories — tap to retry"),
			             cmd=self.action_retry_tvh_root,
			             info_labels={'title': self._("Retry")})
			return

		tags = sorted(tags, key=lambda t: (_tag_sort_key(t), _norm_name(t.get('name') or '')))

		for t in tags:
			name = t.get('name') or ''
			uuid = t.get('uuid') or ''
			if not uuid:
				continue
			self.add_dir(name, cmd=self.live_channels, cat_id=uuid)


	def live_channels(self, cat_id=''):
		if not self._check_tvh_silent():
			# instead of a silent empty list offer a retry
			_, reason, err = self.get_tvh_state()
			if reason == 'unreachable':
				self.add_dir(
					self._("⟳ TVH unreachable — tap to retry"),
					cmd=self.action_retry_tvh_root,
					info_labels={'title': self._("Retry TVH")})
				# show the underlying error for diagnostics too
				self._render_tvh_error_lines(err)
			return

		try:
			channels = self.tvh.get_channels_by_tag(cat_id) if cat_id else self.tvh.get_channels()
		except Exception:
			# the same pattern - invalidate the cache + offer a retry
			if self._add_connlimit_notice():
				return
			try:
				self._invalidate_tvh_login_cache()
			except Exception:
				pass
			self.add_dir(self._("⟳ Failed to load channels — tap to retry"),
			             cmd=self.action_retry_tvh_root,
			             info_labels={'title': self._("Retry")})
			return

		def _num(x):
			try:
				return int(x.get('number') or 0)
			except Exception:
				return 0

		channels = sorted(channels, key=_num)

		epgnow = None
		try:
			epgnow = self.tvh.get_epg_now(limit=5000)
		except Exception:
			pass

		for ch in channels:
			ch_uuid      = ch.get('uuid') or ''
			channel_name = ch.get('name') or ch_uuid
			if not ch_uuid:
				continue

			service_uuid = ''
			try:
				services = ch.get('services') or []
				if services:
					service_uuid = services[0]
			except Exception:
				pass

			icon  = self.tvh.make_icon_url(ch.get('icon_public_url') or None)
			event = epgnow.get(ch_uuid) if isinstance(epgnow, dict) else None
			info  = self._live_info_labels(channel_name, event)

			# EPG title next to the channel name (iVysilani style)
			display_title = channel_name
			try:
				epg_title = (event.get('title') if isinstance(event, dict) else None) or ''
				if isinstance(epg_title, dict):
					epg_title = next(iter(epg_title.values()), '') if epg_title else ''
				epg_title = str(epg_title).strip()
				if epg_title:
					display_title += _I('  (' + epg_title + ')')
			except Exception:
				pass

			self.add_video(
				display_title,
				img=icon,
				info_labels=info,
				cmd=self.play_live,
				channel_uuid=ch_uuid,
				service_uuid=service_uuid,
				channel_title=channel_name,
				download=False
			)


	def play_live(self, channel_uuid, service_uuid='', channel_title=None):
		if not self._check_tvh_silent():
			return

		if channel_uuid:
			url = self._local_play_url('playlive', channel_uuid)
		else:
			url = self.tvh.make_live_stream_url(service_uuid=(service_uuid or None), channel_title=(channel_title or ''))

		play_title = channel_title or self._("Live stream")
		if not channel_title and service_uuid:
			try:
				ch_name = self.tvh.get_channel_name_by_service_uuid(service_uuid)
				if ch_name:
					play_title = ch_name
			except Exception:
				pass

		# with the DVB player selected, force the native DVB player (forced_player=1)
		# -> HW demux -> DVB subtitles. Otherwise the framework player is used.
		# DVB requires BASIC auth on the server.
		play_settings = self._player_settings()
		if self._dvb_player_selected():
			play_settings = dict(play_settings)
			play_settings['forced_player'] = 1   # int! the framework does eServiceReference(stype,...)
			self.log_info('[Tvheadend] live in-app: forced_player=1 '
			              '(native DVB, DVB subtitles)')

		self.add_play(
			play_title, url,
			info_labels={'title': play_title},
			settings=play_settings,
			live=True,
			download=False
		)

	# ------------------------------------------------------------------
	# ARCHIVE (DVR)
	# ------------------------------------------------------------------


	def _local_play_url(self, handler, key):
		"""Address in the local HTTP server of ArchivCZSK, which redirects to the real one. The
		played URL is written to the log, so it must not contain the login."""
		return '%s/%s/%s' % (self.http_endpoint, handler, base64.b64encode(key.encode('utf-8')).decode('utf-8'))

	def _live_info_labels(self, channel_title, event):
		info = {'title': channel_title}
		if not event:
			return info
		epgt = event.get('title') or ''
		sub  = event.get('subtitle') or event.get('summary') or ''
		desc = event.get('description') or ''
		plot_parts = [p for p in (epgt, sub, desc) if p]
		if plot_parts:
			info['plot'] = "\n".join(plot_parts)
		try:
			info['duration'] = int(event.get('stop', 0)) - int(event.get('start', 0))
		except Exception:
			pass
		return info


	def get_url_by_channel_key(self, channel_uuid):
		# light-weight login instead of a full login(silent=True). A full login
		# needlessly starts the cleanup, picon worker and bouquet refresh check -
		# all of that on every playback.
		#
		# The input is a plain channel UUID (the framework
		# PlayliveTVHTTPRequestHandler.decode_channel_key() does the base64 decode
		# in the handler).
		if not self._quick_login_for_http_handler():
			# TVH doesn't respond right now -> close the HTTP handler with 404
			raise AddonErrorException('Tvheadend not reachable')

		channel_uuid = (channel_uuid or '').strip()
		if not channel_uuid:
			raise AddonErrorException('Missing or empty channel uuid')

		service_uuid = None
		try:
			for ch in self.tvh.get_channels():
				if (ch.get('uuid') or '') == channel_uuid:
					services = ch.get('services') or []
					if services:
						service_uuid = services[0]
					break
		except Exception:
			pass

		return self.tvh.make_live_stream_url(
			channel_uuid=channel_uuid,
			service_uuid=service_uuid,
			channel_title=None
		)
