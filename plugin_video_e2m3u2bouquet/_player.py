# -*- coding: utf-8 -*-
"""
ArchivCZSK 4.0 player selection.

Since ArchivCZSK 4.0 the userbouquet player is a setting of the new "player" type (the same as
in the other addons): it offers only players available on the receiver and its values are
the ones of the ArchivCZSK core - "0" default (global player setting), "1" gstplayer,
"2" exteplayer3, "3" DMM player, "4" DVB, "5003" ExteplayerService.

Up to the previous version the addon had its own list "Default|gstplayer|exteplayer3|DVB",
where DVB was "3". On the first start after the update a saved "3" is converted to "4" once
(otherwise DVB would silently fall back to the default player, or become DMM on DMM images).
"""

DVB_PLAYER = '4'


def migrate_player_name(cp):
	"""Converts the saved value of the old player list once (DVB "3" -> "4")."""
	try:
		if str(cp.get_setting('player_name_v4')).lower() == 'true':
			return
		main = getattr(cp.settings, 'main', None)
		el = getattr(main, 'player_name', None) if main is not None else None
		if el is not None and str(getattr(el, 'saved_value', '') or '') == '3':
			el.value = DVB_PLAYER
			el.save()
			try:
				cp.log_info('player_name: DVB from the old player list converted to the new value "4"')
			except Exception:
				pass
		cp.set_setting('player_name_v4', True)
	except Exception as e:
		try:
			cp.log_error('player_name migration failed: %s' % e)
		except Exception:
			pass


def dvb_player_selected(cp):
	"""True when DVB is selected as the userbouquet player."""
	migrate_player_name(cp)
	try:
		return str(cp.get_setting('player_name')).strip() == DVB_PLAYER
	except Exception:
		return False
