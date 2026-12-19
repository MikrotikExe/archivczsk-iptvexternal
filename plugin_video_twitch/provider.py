# -*- coding: utf-8 -*-
import re
from time import strftime, localtime
import calendar
from time import strptime

from tools_archivczsk.contentprovider.provider import CommonContentProvider
from tools_archivczsk.string_utils import _I, _C

from .twitch_api import TwitchApi, TwitchLoginError

FAVOURITES_FILE = 'favourites'

CLIP_PERIODS = (
	('LAST_DAY', 'Clips - last 24 hours'),
	('LAST_WEEK', 'Clips - last week'),
	('LAST_MONTH', 'Clips - last month'),
	('ALL_TIME', 'Clips - all time'),
)


def _count(value):
	"""12345 -> '12 345'"""
	try:
		return '{:,}'.format(int(value)).replace(',', ' ')
	except Exception:
		return '0'


def _duration(seconds):
	try:
		seconds = int(seconds)
	except Exception:
		return ''
	if seconds <= 0:
		return ''
	return '%d:%02d:%02d' % (seconds // 3600, (seconds % 3600) // 60, seconds % 60)


def _date(value):
	"""'2026-12-19T09:00:50Z' -> local '19.12.2026 10:00'"""
	try:
		return strftime('%d.%m.%Y %H:%M', localtime(calendar.timegm(strptime(value[:19], '%Y-%m-%dT%H:%M:%S'))))
	except Exception:
		return ''


class TwitchContentProvider(CommonContentProvider):
	def __init__(self):
		CommonContentProvider.__init__(self, 'Twitch')
		self.api = TwitchApi(self)

	# ##################################################################################################################

	def _call(self, fn, *args, **kwargs):
		# server call with a common error message - returns None on failure
		try:
			return fn(*args, **kwargs)
		except TwitchLoginError:
			self.show_error(self._("Your Twitch sign-in is no longer valid. Please sign out and sign in again from the main menu of the addon."))
			return None
		except Exception as e:
			self.log_exception()
			self.show_error(self._("Failed to load data from twitch.tv.") + '\n' + str(e))
			return None

	def noop(self):
		return

	# ##################################################################################################################

	def root(self):
		self.add_search_dir()
		if self.api.logged_in():
			self.add_dir(self._("Followed channels"), cmd=self.list_followed)
		self.add_dir(self._("Favourite channels"), cmd=self.list_favourites)
		self.add_dir(self._("Live streams"), cmd=self.list_streams, languages=self._language_setting())
		self.add_dir(self._("Slovak and Czech streams"), cmd=self.list_streams, languages='SK,CS')
		self.add_dir(self._("Categories"), cmd=self.list_games)

		if self.api.logged_in():
			self.add_video(_I(self._("Sign out (%s)") % self.api.user_name()), download=False, cmd=self.sign_out)
		else:
			info_labels = {'plot': self._("Sign-in is optional. It adds the channels you follow and plays videos that are for subscribers of a channel only, if you subscribe to it.")}
			self.add_video(_I(self._("Sign in with a code")), info_labels=info_labels, download=False, cmd=self.sign_in)

	# ##################################################################################################################
	# sign-in by a code confirmed on twitch.tv/activate - no password is entered in the receiver
	# ##################################################################################################################

	def sign_in(self):
		try:
			device = self.api.request_device_code()
		except Exception as e:
			self.log_exception()
			self.show_error(self._("Could not get a sign-in code: %s") % str(e))
			return

		msg = self._("Sign in with a code:\n\n"
		             "1) On a phone or PC open:  %s\n"
		             "2) Sign in to your Twitch account and enter this code:\n\n        %s\n\n"
		             "Waiting for confirmation... (press Back to cancel)") % ('twitch.tv/activate', device['user_code'])

		try:
			interval = max(3, int(device.get('interval') or 5))
			rounds = max(10, int(device.get('expires_in') or 600) // interval)
		except Exception:
			interval, rounds = 5, 120

		signed = False
		for i in range(min(rounds, 240)):
			if self.show_info(msg, noexit=True, timeout=interval) == False:
				self.log_info('Sign-in canceled by user')
				return
			try:
				signed = self.api.poll_device_code(device['device_code'])
			except Exception as e:
				self.log_error('Sign-in failed: %s' % str(e))
				self.show_error(self._("Sign-in failed: %s") % str(e))
				return
			if signed:
				break

		if signed:
			self.log_info('Signed in to Twitch')
			# the main menu can't be refreshed from here - the same way as in the other addons with sign-in by code
			self.show_info(self._("Signed in as %s. Please exit the addon and open it again.") % self.api.user_name())
		else:
			self.show_error(self._("The code was not confirmed in time. Please try again."))

	def sign_out(self):
		if self.get_yes_no_input(self._("Do you really want to sign out of your Twitch account?")):
			self.api.sign_out()
			self.show_info(self._("Signed out. Please exit the addon and open it again."))

	def list_followed(self, cursor=None):
		ret = self._call(self.api.get_followed, cursor)
		if ret is None:
			return
		channels, next_cursor = ret

		# streaming channels first
		channels.sort(key=lambda c: 0 if c.get('stream') else 1)
		for channel in channels:
			self.add_channel(channel)

		if next_cursor:
			self.add_next(cmd=self.list_followed, cursor=next_cursor)
		elif not channels and not cursor:
			self.show_info(self._("Your account doesn't follow any channel."), noexit=True)

	def _language_setting(self):
		value = self.get_setting('stream_language') or 'all'
		return '' if value == 'all' else value

	# ##################################################################################################################
	# lists
	# ##################################################################################################################

	def list_streams(self, languages='', game=None, cursor=None):
		ret = self._call(self.api.get_streams, cursor, languages, game)
		if ret is None:
			return
		streams, next_cursor = ret

		for stream in streams:
			# inside a category the category name would only repeat on every line
			self.add_stream(stream, show_game=not game)

		if next_cursor:
			self.add_next(cmd=self.list_streams, languages=languages, game=game, cursor=next_cursor)
		elif not streams and not cursor:
			self.show_info(self._("Nobody is streaming here right now."), noexit=True)

	def list_games(self, cursor=None):
		ret = self._call(self.api.get_games, cursor)
		if ret is None:
			return
		games, next_cursor = ret

		for game in games:
			self.add_game(game)

		if next_cursor:
			self.add_next(cmd=self.list_games, cursor=next_cursor)

	def search(self, keyword, search_id=None):
		ret = self._call(self.api.search, keyword)
		if ret is None:
			return
		channels, games, streams = ret

		for channel in channels:
			self.add_channel(channel)
		for game in games:
			self.add_game(game)

		# streams of the channels listed above would be there twice
		listed = set((c.get('login') or '').lower() for c in channels)
		for stream in streams:
			if ((stream.get('broadcaster') or {}).get('login') or '').lower() not in listed:
				self.add_stream(stream)

		if not channels and not games and not streams:
			self.show_info(self._("Nothing found."), noexit=True)

	# ##################################################################################################################
	# items
	# ##################################################################################################################

	def add_stream(self, stream, show_game=True):
		broadcaster = stream.get('broadcaster') or {}
		login = broadcaster.get('login')
		if not login:
			return

		name = broadcaster.get('displayName') or login
		game = (stream.get('game') or {}).get('displayName') or ''
		viewers = _count(stream.get('viewersCount'))

		note = game if show_game else (stream.get('title') or '')
		title = name + ('  ' + _I(note) if note else '')
		plot = '%s\n%s' % (stream.get('title') or '', ' | '.join(x for x in (game, self._("%s viewers") % viewers) if x))
		info_labels = {'title': name, 'plot': plot}

		menu = self.create_ctx_menu()
		menu.add_menu_item(self._("Open channel"), cmd=self.list_channel, login=login)
		self._favourite_menu(menu, login)

		self.add_video(title, stream.get('previewImageURL'), info_labels, menu, download=False, cmd=self.play_live, login=login, stream_title=name)

	def add_game(self, game):
		if not game.get('name'):
			return
		name = game.get('displayName') or game['name']
		info_labels = {'title': name, 'plot': self._("%s viewers") % _count(game.get('viewersCount'))}
		self.add_dir(name, game.get('boxArtURL'), info_labels, cmd=self.list_streams, languages=self._language_setting(), game=game['name'])

	def add_channel(self, channel):
		login = channel.get('login')
		if not login:
			return

		name = channel.get('displayName') or login
		stream = channel.get('stream') if isinstance(channel.get('stream'), dict) else None
		followers = _count((channel.get('followers') or {}).get('totalCount'))

		lines = []
		if stream:
			game = (stream.get('game') or {}).get('displayName') or ''
			lines.append('%s: %s' % (self._("Live now"), ' | '.join(x for x in (game, self._("%s viewers") % _count(stream.get('viewersCount'))) if x)))
			if stream.get('title'):
				lines.append(stream['title'])
		lines.append(self._("%s followers") % followers)
		if channel.get('description'):
			lines.append('')
			lines.append(channel['description'])

		title = name
		if stream:
			title += '  ' + _C('red', self._("LIVE"))

		menu = self.create_ctx_menu()
		self._favourite_menu(menu, login)
		self.add_dir(title, channel.get('profileImageURL'), {'title': name, 'plot': '\n'.join(lines)}, menu, cmd=self.list_channel, login=login)

	# ##################################################################################################################
	# channel
	# ##################################################################################################################

	def list_channel(self, login):
		channel = self._call(self.api.get_user, login)
		if channel is None:
			self.show_error(self._("Channel not found."))
			return

		name = channel.get('displayName') or login
		stream = channel.get('stream') if isinstance(channel.get('stream'), dict) else None

		if stream:
			game = (stream.get('game') or {}).get('displayName') or ''
			title = '%s  %s' % (_C('red', self._("LIVE")), _I(stream.get('title') or game or name))
			plot = '%s\n%s' % (stream.get('title') or '', ' | '.join(x for x in (game, self._("%s viewers") % _count(stream.get('viewersCount'))) if x))
			self.add_video(title, stream.get('previewImageURL'), {'title': name, 'plot': plot}, download=False, cmd=self.play_live, login=login, stream_title=name)
		else:
			self.add_video(_C('grey', self._("The channel is not streaming right now")), channel.get('profileImageURL'), {'title': name}, download=False, cmd=self.noop)

		self.add_dir(self._("Past broadcasts and videos"), cmd=self.list_videos, login=login)
		for period, label in CLIP_PERIODS:
			self.add_dir(self._(label), cmd=self.list_clips, login=login, period=period)

		if self.is_favourite(login):
			self.add_video(_I(self._("Remove from favourite channels")), download=False, cmd=self.favourite_remove, login=login)
		else:
			self.add_video(_I(self._("Add to favourite channels")), download=False, cmd=self.favourite_add, login=login)

	def list_videos(self, login, cursor=None):
		ret = self._call(self.api.get_videos, login, cursor)
		if ret is None:
			return
		videos, next_cursor = ret

		for video in videos:
			if not video.get('id'):
				continue
			name = video.get('title') or ''
			date = _date(video.get('publishedAt') or '')
			game = (video.get('game') or {}).get('displayName') or ''
			title = '%s  %s' % (date[:10], name) if date else name
			plot = ' | '.join(x for x in (date, game, _duration(video.get('lengthSeconds')), self._("%s views") % _count(video.get('viewCount'))) if x)
			if video.get('resourceRestriction'):
				title += _I(' *')
				plot = self._("For subscribers of the channel only.") + '\n' + plot
			info_labels = {'title': name, 'plot': plot}
			if video.get('lengthSeconds'):
				info_labels['duration'] = video['lengthSeconds']
			self.add_video(title, video.get('previewThumbnailURL'), info_labels, cmd=self.play_video, video_id=video['id'], video_title=name)

		if next_cursor:
			self.add_next(cmd=self.list_videos, login=login, cursor=next_cursor)
		elif not videos and not cursor:
			self.show_info(self._("This channel has no videos."), noexit=True)

	def list_clips(self, login, period='LAST_WEEK'):
		clips = self._call(self.api.get_clips, login, period)
		if clips is None:
			return

		for clip in clips:
			if not clip.get('slug'):
				continue
			name = clip.get('title') or clip['slug']
			game = (clip.get('game') or {}).get('displayName') or ''
			plot = ' | '.join(x for x in (_date(clip.get('createdAt') or ''), game, self._("%s views") % _count(clip.get('viewCount'))) if x)
			info_labels = {'title': name, 'plot': plot}
			if clip.get('durationSeconds'):
				info_labels['duration'] = clip['durationSeconds']
			self.add_video(name, clip.get('thumbnailURL'), info_labels, cmd=self.play_clip, slug=clip['slug'], clip_title=name)

		if not clips:
			self.show_info(self._("No clips for this period."), noexit=True)

	# ##################################################################################################################
	# favourite channels - kept in the addon data, no account is needed
	# ##################################################################################################################

	def get_favourites(self):
		data = self.load_cached_data(FAVOURITES_FILE)
		channels = data.get('channels') if isinstance(data, dict) else None
		return [c for c in (channels or []) if c]

	def is_favourite(self, login):
		return login.lower() in [c.lower() for c in self.get_favourites()]

	def _favourite_menu(self, menu, login):
		if self.is_favourite(login):
			menu.add_menu_item(self._("Remove from favourite channels"), cmd=self.favourite_remove, login=login)
		else:
			menu.add_menu_item(self._("Add to favourite channels"), cmd=self.favourite_add, login=login)

	def favourite_add(self, login):
		channels = self.get_favourites()
		if login.lower() not in [c.lower() for c in channels]:
			channels.append(login)
			self.save_cached_data(FAVOURITES_FILE, {'channels': channels})
		self.refresh_screen()

	def favourite_remove(self, login):
		channels = [c for c in self.get_favourites() if c.lower() != login.lower()]
		self.save_cached_data(FAVOURITES_FILE, {'channels': channels})
		self.refresh_screen()

	def list_favourites(self):
		logins = self.get_favourites()
		if not logins:
			self.show_info(self._("No favourite channels yet. Add a channel from its menu or from the channel page."), noexit=True)
			return

		channels = self._call(self.api.get_users, logins)
		if channels is None:
			return

		# streaming channels first
		channels.sort(key=lambda c: 0 if c.get('stream') else 1)
		for channel in channels:
			self.add_channel(channel)

	# ##################################################################################################################
	# playback
	# ##################################################################################################################

	def play_live(self, login, stream_title=''):
		url = self._call(self.api.get_live_url, login)
		if url and not self._add_hls_streams(url, stream_title, live=True):
			self.show_error(self._("The stream is not available. The channel may have just stopped streaming."))

	def play_video(self, video_id, video_title=''):
		url = self._call(self.api.get_video_url, video_id)
		if url and not self._add_hls_streams(url, video_title, live=False):
			self.show_error(self._("The video is not available. It may be for subscribers only or it was removed."))

	def play_clip(self, slug, clip_title=''):
		urls = self._call(self.api.get_clip_urls, slug)
		if urls is None:
			return

		max_height = self._max_height()
		allowed = [u for u in urls if not max_height or not u['quality'].isdigit() or int(u['quality']) <= max_height] or urls[-1:]
		for u in allowed:
			quality = (u['quality'] + 'p') if u['quality'].isdigit() else (u['quality'] or 'mp4')
			if u['fps'] > 30:
				quality += '%d' % u['fps']
			self.add_play(clip_title, u['url'], info_labels={'quality': quality})

		if not allowed:
			self.show_error(self._("The clip is not available."))

	def _max_height(self):
		try:
			return int(self.get_setting('max_resolution') or 0)
		except Exception:
			return 0

	def _add_hls_streams(self, master_url, title, live):
		"""Offers the variants of the master playlist. They are complete streams (video with audio), so
		the player gets their addresses directly. Returns the number of offered streams."""
		streams = self.get_hls_streams(master_url, self.api.req_session)
		max_height = self._max_height()
		audio_only = self.get_setting('audio_only')

		video = []
		audio = []
		for s in streams or []:
			m = re.search(r'x(\d+)', s.get('resolution') or '')
			if not m:
				audio.append(s)
				continue
			s['height'] = int(m.group(1))
			video.append(s)

		allowed = [s for s in video if not max_height or s['height'] <= max_height]
		if not allowed and video:
			# nothing fits the limit - offer the lowest one
			allowed = [min(video, key=lambda s: s['height'])]

		count = 0
		for s in allowed:
			quality = '%dp' % s['height']
			try:
				fps = int(round(float(s.get('frame-rate') or 0)))
			except Exception:
				fps = 0
			if fps > 30:
				quality += '%d' % fps
			self.add_play(title, s['url'], info_labels={'quality': quality, 'bandwidth': int(s['bandwidth'])}, live=live)
			count += 1

		if audio and (audio_only or not count):
			self.add_play(title, audio[0]['url'], info_labels={'quality': self._("audio only"), 'bandwidth': int(audio[0]['bandwidth'])}, live=live)
			count += 1

		return count
