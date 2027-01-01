# -*- coding: utf-8 -*-
from tools_archivczsk.contentprovider.archivczsk_provider import ArchivCZSKContentProvider
from tools_archivczsk.http_handler.playlive import PlayliveTVHTTPRequestHandler

from .provider import TvheadendContentProvider

# The HTSP mode is used ONLY for data (channels/EPG/DVR via port 9982).
# Streaming goes DIRECTLY through the TVH HTTP endpoint (stream/channelid/, dvrfile/)
# on port 9981 - like the classic HTTP mode. So the framework
# PlayliveTVHTTPRequestHandler is enough (base64 decode of the channel key + redirect
# to the stream URL + built-in 15-min LRU cache). An own HTSP->MPEG-TS proxy
# (P_htsp endpoint) was removed - exteplayer3 has no demuxer API like Kodi pvr.hts,
# so native HTSP streaming on Enigma isn't possible.


class TvheadendHTTPRequestHandler(PlayliveTVHTTPRequestHandler):
	"""Adds the recordings. Everything is played through the local endpoint (redirect to the
	server), because ArchivCZSK writes the played URL to the log and the direct one contains
	the user name and password."""

	def P_playdvr(self, request, path):
		url = self.cp.get_url_by_dvr_key(self.decode_channel_key(path))
		if not url:
			return self.reply_error404(request)
		return self.reply_redirect(request, url)


def main(addon):
	return ArchivCZSKContentProvider(TvheadendContentProvider, addon,
	                                  http_cls=TvheadendHTTPRequestHandler)
