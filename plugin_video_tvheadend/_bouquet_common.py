# -*- coding: utf-8 -*-
import re
import os
import io as _io
from tools_archivczsk.six import string_types as basestring
from tools_archivczsk.string_utils import strip_accents


def _open_utf8(path, mode='r'):
	"""Opens a file with UTF-8 encoding compatibly with Py2 and Py3."""
	return _io.open(path, mode, encoding='utf-8', errors='ignore')


class BouquetCommonMixin(object):
	"""Common helper methods for TvheadendBouquetXmlEpgGenerator:
	logging, settings coercion, tag normalisation, language pick."""

	def _log(self, msg):
		"""Log via the framework cp.log_info(), which goes directly to
		/tmp/archivCZSK.log (print() and logging.getLogger() don't get there -
		the archivCZSK framework captures only its own logger).
		Follow with: `grep '\\[Tvheadend' /tmp/archivCZSK.log`
		"""
		try:
			self.cp.log_debug('[Tvheadend.bouquet] ' + str(msg))
		except Exception:
			pass

	def get_setting(self, name):
		# The hardcoded overrides `enable_xmlepg=False`, `xmlepg_dir=''`,
		# `xmlepg_days=0` were removed (they date from the time the plugin used its
		# own custom EPG injection path and wanted to block the framework XML EPG
		# export). Now the framework `EnigmaEpgGenerator` is supposed to RUN - the
		# settings are read from the user settings.xml as bool/int.

		# No direct reading of /etc/enigma2/settings with an own parser - the
		# framework self.cp.get_setting() returns an already parsed and type-correct
		# value (bool/int/str by the settings.xml type=). Wrapped only for the legacy
		# bool/int coercion of a str result from the framework for the old settings
		# format.
		# tools.archivczsk 3.15+ (ArchivCZSK 3.7.1): BouquetGenerator asks for
		# 'enable_tsconvert' (stream conversion to TS via /playlivets/). TVH sends a
		# ready MPEG-TS, the conversion makes no sense and the addon has no such
		# setting - False is returned directly, otherwise the framework would log
		# "Cannot retrieve setting 'enable_tsconvert'" on every generation.
		if name == 'enable_tsconvert':
			return False

		try:
			val = self.cp.get_setting(name)
		except Exception:
			val = None

		if name in (
			"enable_userbouquet", "enable_userbouquet_radio",
			"userbouquet_categories",
			"enable_picons",
			# enable_xmlepg bool toggle (framework default name)
			"enable_xmlepg",
		):
			# enable_xmlepg default=True (settings.xml has default="true"), so for a
			# fresh install before the first settings save True is returned when the
			# setting isn't in the config.
			default = True if name == "enable_xmlepg" else False
			return self._to_bool(val, default=default)

		# framework default name `xmlepg_days`
		if name == "xmlepg_days":
			return self._to_int(val, default=7)

		# text settings
		if name in ("xmlepg_dir", "player_name",
		            "userbouquet_custom_name_tv", "userbouquet_custom_name_radio"):
			return val if val is not None and val != "" else ""

		return val

	def _to_bool(self, v, default=False):
		if isinstance(v, bool):
			return v
		if v is None:
			return default
		try:
			s = str(v).strip().lower()
		except Exception:
			return default
		if s in ("1", "true", "yes", "on", "enabled"):
			return True
		if s in ("0", "false", "no", "off", "disabled"):
			return False
		return default

	def _to_int(self, v, default=0):
		try:
			return int(v)
		except Exception:
			return default

	def _safe_int(self, v, default=10**6):
		try:
			return int(v)
		except Exception:
			return default

	def _normalize_tag_name(self, s):
		s = (s or "").strip().lower()
		s = strip_accents(s) if s else ''   # e.g. accented 'radio' -> radio
		s = re.sub(r"\s+", " ", s)
		return s

	def _pick(self, val):
		if not val:
			return ""
		if isinstance(val, basestring):
			return val
		if isinstance(val, dict):
			for k in ('slk', 'slo', 'ces', 'cze', 'eng'):
				if k in val and val[k]:
					return val[k]
			for v in val.values():
				if v:
					return v
		return ""


	def _read_lines(self, path):
		try:
			if not os.path.isfile(path):
				return []
			with _open_utf8(path, "r") as f:
				return f.read().splitlines()
		except Exception:
			return []

	def _write_lines(self, path, lines):
		try:
			with _open_utf8(path, "w") as f:
				f.write("\n".join(lines) + "\n")
			return True
		except Exception:
			return False
