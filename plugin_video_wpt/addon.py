# -*- coding: utf-8 -*-
from tools_archivczsk.contentprovider.archivczsk_provider import ArchivCZSKContentProvider
from .provider import WPTContentProvider
from .http_handler import WPTHTTPRequestHandler

# #################################################################################################

def main(addon):
	return ArchivCZSKContentProvider(WPTContentProvider, addon, http_cls=WPTHTTPRequestHandler)
