# -*- coding: utf-8 -*-
from __future__ import absolute_import, unicode_literals

import re
import time

from tools_archivczsk.contentprovider.exception import AddonErrorException

try:
	from tools_archivczsk.six.moves.urllib.parse import urlparse, urlunparse, quote, urlencode
except Exception:
	try:
		from urllib.parse import urlparse, urlunparse, quote, urlencode
	except ImportError:
		from urlparse import urlparse, urlunparse
		from urllib import quote, urlencode


class TvhStreamUrlMixin(object):
	"""Building of the stream URLs (live/DVR) for the Tvheadend class.
	Uses the class-level constants STREAM_*_ENDPOINT/PREFER_CHANNEL_STREAM/
	USE_TITLE_PARAM, self._url (core) and self.is_htsp_mode (HTSP mixin) via MRO."""

	def _url_with_creds(self, full_url):
		user = (self.cp.get_setting('username') or '').strip()
		pwd  = (self.cp.get_setting('password') or '')
		if not user:
			return full_url
		u = urlparse(full_url)
		netloc = '%s:%s@%s' % (quote(user, safe=''), quote(pwd, safe=''), u.netloc)
		return urlunparse((u.scheme, netloc, u.path, u.params, u.query, u.fragment))

	def _build_stream_url(self, endpoint_path, profile=None, channel_title=None):
		url = self._url(endpoint_path)
		params = {}
		if profile:
			params['profile'] = profile
		if self.USE_TITLE_PARAM and channel_title:
			try:
				ct = str(channel_title).strip()
				if ct:
					params['title'] = ct
			except Exception:
				pass
		if params:
			url = url + '?' + urlencode(params)
		return self._url_with_creds(url)

	def make_live_stream_url(self, channel_uuid=None, service_uuid=None, channel_title=None):
		profile = (self.cp.get_setting('profile') or 'pass').strip()
		# a custom profile name takes precedence over the fixed list
		try:
			custom = (self.cp.get_setting('profile_custom') or '').strip()
		except Exception:
			custom = ''
		if custom:
			profile = custom

		# HTSP mode: the stream goes DIRECTLY through the TVH HTTP endpoint (like the
		# 9981 mode) - no own proxy/remux via 18888 (the player refused it). The HTSP
		# channel_uuid is the numeric channelId, which the stream/channelid/ endpoint
		# takes directly. TVH sends a ready TS (descrambled).
		if self.is_htsp_mode() and channel_uuid:
			return self._build_stream_url(
				self.STREAM_CHID_ENDPOINT % channel_uuid,
				profile=profile, channel_title=channel_title
			)

		if self.PREFER_CHANNEL_STREAM and channel_uuid:
			return self._build_stream_url(
				self.STREAM_CH_ENDPOINT % channel_uuid,
				profile=profile, channel_title=channel_title
			)
		if service_uuid:
			return self._build_stream_url(
				self.STREAM_SVC_ENDPOINT % service_uuid,
				profile=profile, channel_title=channel_title
			)
		if channel_uuid:
			return self._build_stream_url(
				self.STREAM_CHID_ENDPOINT % channel_uuid,
				profile=profile, channel_title=channel_title
			)
		raise AddonErrorException(self._("Missing channel/service identifier for streaming."))

	def make_dvr_url(self, entry_url_field):
		if not entry_url_field:
			return None
		# HTSP mode: marker 'htsp_dvr:<idStr>' -> DIRECT TVH HTTP URL
		# (dvrfile/<idStr>), like the 9981 mode. No proxy via 18888.
		# type(u''): the marker is unicode on py2 and `str` didn't match it there
		if isinstance(entry_url_field, type(u'')) and entry_url_field.startswith('htsp_dvr:'):
			id_str = entry_url_field.split(':', 1)[1]  # hex idStr
			return self._url_with_creds(self._url('dvrfile/%s' % id_str))
		return self._url_with_creds(self._url(entry_url_field))

	def make_dvr_ticket_url(self, entry_url):
		"""URL of a recording for the redirect from the local endpoint. The player repeats the
		redirect on every seek and then doesn't send the login from the redirect again, so
		the URL gets a ticket: a temporary permission of the server for this one file."""
		url = self.make_dvr_url(entry_url)
		# one seek is a series of requests, so the ticket is kept for a moment (the server
		# keeps it valid for 30 s at least)
		last = getattr(self, '_dvr_ticket', None)
		if last and last[0] == url and 0 <= time.time() - last[2] < 20:
			return url + '?ticket=' + last[1]
		try:
			with self._req_lock:
				self._apply_auth_to_session()
				resp = self.req.get(self._url('play/ticket/' + entry_url), timeout=10)
			ticket = re.search(r'[?&]ticket=([0-9a-fA-F]+)', resp.text) if resp.status_code == 200 else None
			if ticket:
				self._dvr_ticket = (url, ticket.group(1), time.time())
				return url + '?ticket=' + ticket.group(1)
			self._log('no ticket for the recording (HTTP %s)' % resp.status_code)
		except Exception as e:
			self._log('no ticket for the recording: %s' % type(e).__name__)
		return url
