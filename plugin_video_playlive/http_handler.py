# -*- coding: utf-8 -*-

from tools_archivczsk.http_handler.hls import HlsHTTPRequestHandler
from tools_archivczsk.http_handler.dash import DashHTTPRequestHandler

# #################################################################################################
# HTTP handler for PlayLive - HLS for trailers, DASH for paid broadcasts.
# License requests go through the api.playlive.net proxy (requires privacy mode).
# #################################################################################################


class PlayLiveHTTPRequestHandler(HlsHTTPRequestHandler, DashHTTPRequestHandler):
	def __init__(self, content_provider, addon):
		super(PlayLiveHTTPRequestHandler, self).__init__(content_provider, addon)
		self.hls_proxy_variants = False
		self.hls_proxy_segments = False
		self.dash_proxy_segments = False
		self.dash_internal_decrypt = True

	# #################################################################################################

	def get_drm_license(self, drm_info, lic_request):
		"""Override for the PlayLive license proxy - adds _sessid to the URL and the right headers."""
		license_url = drm_info.get('license_url', '')

		# the PlayLive license proxy requires the sessid in the URL
		sessid = drm_info.get('sessid', '')
		if sessid and '_sessid=' not in license_url:
			license_url = license_url + ('&' if '?' in license_url else '?') + '_sessid=' + sessid

		headers = dict(drm_info.get('headers', {}))
		# the license proxy requires these headers
		headers.setdefault('Content-Type', 'application/octet-stream')
		headers.setdefault('Origin', 'https://playlive.net')
		headers.setdefault('Referer', 'https://playlive.net/')

		content = None
		try:
			response = self.req_session.post(license_url, data=lic_request, headers=headers, timeout=20)
			if response.status_code == 200:
				content = response.content
			else:
				# deliberately without the URL - it contains _sessid and logs are sent with bug reports
				self.cp.log_error("Failed to get license from PlayLive: HTTP %d" % response.status_code)
		except Exception as e:
			self.cp.log_error("Failed to get license from PlayLive: %s" % type(e).__name__)

		return content
