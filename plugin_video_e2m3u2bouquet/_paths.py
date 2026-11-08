# -*- coding: utf-8 -*-
"""
Persistent data directory for the stamp files.

The .stamp files used to live in /tmp (tmpfs), which is typically wiped on reboot.
Now they are stored in the ArchivCZSK plugin data directory, which survives a
reboot. The image cache (picons) stays in /tmp because it can be regenerated and
tmpfs is fast for frequent GUI access.
data_dir lookup: tried top to bottom, the first writable one wins.
"""

from __future__ import absolute_import, unicode_literals, print_function

import os


_ADDON_ID = 'plugin.video.e2m3u2bouquet'

_DATA_DIR_CANDIDATES = (
	# ArchivCZSK conventional path (preferred)
	'/usr/lib/enigma2/python/Plugins/Extensions/archivCZSK/resources/data/' + _ADDON_ID,
	'/etc/archivczsk/' + _ADDON_ID,
	'/etc/enigma2/' + _ADDON_ID,
	# last fallback when none of the above is writable
	'/tmp',
)

# cache: stored once, no re-check on every call
_DATA_DIR_RESOLVED = None


def _try_make_writable(path):
	"""Tries to create the directory and tests writability. Returns True/False."""
	try:
		if not os.path.isdir(path):
			os.makedirs(path)
		test = os.path.join(path, '.write_test')
		with open(test, 'w') as f:
			f.write('1')
		os.remove(test)
		return True
	except Exception:
		return False


def get_data_dir():
	"""Returns the directory for the plugin's stamp/state files.

	Lazily finds a writable location (the result is cached). On the first call it
	walks _DATA_DIR_CANDIDATES, creates the first writable path and returns it.
	Later calls return the cached value (no stat() calls).

	Guarantee: always returns a writable string path. In the worst case /tmp.
	"""
	global _DATA_DIR_RESOLVED
	if _DATA_DIR_RESOLVED is not None:
		return _DATA_DIR_RESOLVED

	for candidate in _DATA_DIR_CANDIDATES:
		if _try_make_writable(candidate):
			_DATA_DIR_RESOLVED = candidate
			try:
				print('[plugin.e2m3u2bouquet] using data dir: %s' % candidate)
			except Exception:
				pass
			return _DATA_DIR_RESOLVED

	# theoretically unreachable, but defensive
	_DATA_DIR_RESOLVED = '/tmp'
	return _DATA_DIR_RESOLVED


def data_path(name):
	"""Returns the absolute path of a file in the data dir.

	`name` is a base name only (no /tmp/ prefix, no /).
	Example: data_path('bouquet_refresh.stamp') ->
	         '/usr/lib/enigma2/.../plugin.video.tvheadend/bouquet_refresh.stamp'
	"""
	return os.path.join(get_data_dir(), name)
