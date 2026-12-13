# -*- coding: utf-8 -*-
from tools_archivczsk.http_handler.hls import HlsHTTPRequestHandler

# #################################################################################################
# The streams are plain HLS without DRM (live = Amagi, VOD = Kaltura). The handler only cuts the
# master playlist to the selected quality, variants and segments go directly from the CDN.
# #################################################################################################


class WPTHTTPRequestHandler(HlsHTTPRequestHandler):
	def __init__(self, content_provider, addon):
		super(WPTHTTPRequestHandler, self).__init__(content_provider, addon)
		self.hls_proxy_variants = False
		self.hls_proxy_segments = False
