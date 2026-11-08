# -*- coding: utf-8 -*-

import re

from tools_archivczsk.http_handler.hls import HlsHTTPRequestHandler, HlsMasterProcessor
from tools_archivczsk.http_handler.dash import DashHTTPRequestHandler

# #################################################################################################
# OKTAGON.tv runs on the Tivio platform (like JOJ Play).
#
# If live/PPV streams get protected by Widevine DRM, internal decryption has to be enabled:
#   self.dash_internal_decrypt = True
# and get_video_source_info() in oktagontv.py has to request {"encryption":"widevine"} and load
# the license URL. DRM is supported by tools_cenc (wvl3 CDM). For now the streams are assumed to be clear.
# #################################################################################################


class OktagonTVHlsMasterProcessor(HlsMasterProcessor):
	"""Tivio sometimes writes the variant URIs of a live master playlist as
	'v720/index.m3u8&end=...' (an '&' where a '?' should be) - the CDN answers 404 for
	such a URI and the player ends on EOF. The '&' is fixed to '?' before processing."""
	def process(self, mp_data=None):
		if mp_data:
			mp_data = re.sub(r'\.m3u8&', '.m3u8?', mp_data)
		return super(OktagonTVHlsMasterProcessor, self).process(mp_data)


# #################################################################################################

class OktagonTVHTTPRequestHandler(HlsHTTPRequestHandler, DashHTTPRequestHandler):
	def __init__(self, content_provider, addon):
		super(OktagonTVHTTPRequestHandler, self).__init__(content_provider, addon)
		self.hls_proxy_variants = False
		self.hls_proxy_segments = False
		self.dash_proxy_segments = False
		self.dash_internal_decrypt = False
		self.hls_master_processor = OktagonTVHlsMasterProcessor
