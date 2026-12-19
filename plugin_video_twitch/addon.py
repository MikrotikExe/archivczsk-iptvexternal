# -*- coding: utf-8 -*-
from tools_archivczsk.contentprovider.archivczsk_provider import ArchivCZSKContentProvider
from .provider import TwitchContentProvider

# #################################################################################################

def main(addon):
	return ArchivCZSKContentProvider(TwitchContentProvider, addon)
