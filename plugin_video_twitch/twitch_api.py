# -*- coding: utf-8 -*-
# Client for twitch.tv - the same public interface (GraphQL) the web player uses. No account is needed.
# The code is written to run on Python 2 and 3.
import json
import random
import re

try:
	from urllib import quote
except ImportError:
	from urllib.parse import quote

GQL_URL = 'https://gql.twitch.tv/gql'
USHER_URL = 'https://usher.ttvnw.net'

# Public identifier of the web player - the same for every visitor of the site, it is not a user credential.
CLIENT_ID = 'kimne78kx3ncx6brgo4mv6wki5h1ko'

# Sign-in is by a code, the same way the TV applications of Twitch do it: the user confirms the code on
# twitch.tv/activate, no password is entered in the receiver. The code sign-in is offered only to the TV
# application, so after sign-in the requests are sent the way that application sends them.
AUTH_URL = 'https://id.twitch.tv/oauth2'
HELIX_URL = 'https://api.twitch.tv/helix'
# the only permission the addon asks for: reading the list of followed channels
LOGIN_SCOPES = 'user:read:follows'
TV_CLIENT_ID = 'ue6666qo983tsx6so1t0vnawi233wa'
LOGIN_FILE = 'login'

PAGE_SIZE = 30
TIMEOUT = 20

# parameters the players send when they ask for a playback token
TOKEN_PARAMS = '{platform:"web", playerBackend:"mediaplayer", playerType:"site"}'
TV_TOKEN_PARAMS = '{platform:"android", playerBackend:"mediaplayer", playerType:"androidtv"}'

STREAM_FIELDS = ('id title type viewersCount previewImageURL(width:320,height:180) '
                 'broadcaster{login displayName} game{name displayName}')
USER_FIELDS = ('login displayName description profileImageURL(width:300) followers{totalCount} '
               'stream{id title type viewersCount previewImageURL(width:320,height:180) game{name displayName}}')
GAME_FIELDS = 'id name displayName viewersCount boxArtURL(width:285,height:380)'


class TwitchError(Exception):
	pass


class TwitchLoginError(TwitchError):
	"""The saved sign-in is no longer valid."""
	pass


def _edges(conn):
	"""Nodes and paging data of a GraphQL connection -> (nodes, cursor of the last one, has next page)."""
	if not isinstance(conn, dict):
		return [], None, False

	nodes = []
	cursor = None
	for edge in conn.get('edges') or []:
		if not isinstance(edge, dict):
			continue
		node = edge.get('node') or edge.get('item')
		if isinstance(node, dict):
			nodes.append(node)
			cursor = edge.get('cursor') or cursor

	has_next = bool((conn.get('pageInfo') or {}).get('hasNextPage')) and bool(cursor)
	return nodes, cursor, has_next


def _languages(languages):
	"""'SK,CS' -> GraphQL enum list. Only two-letter codes are let through."""
	codes = [c for c in (languages or '').upper().split(',') if re.match(r'^[A-Z]{2}$', c)]
	return ('options:{broadcasterLanguages:[%s]}' % ','.join(codes)) if codes else ''


class TwitchApi(object):
	def __init__(self, content_provider):
		self.cp = content_provider
		self.req_session = content_provider.get_requests_session()
		self.login = {}
		self.load_login()

	# ##############################################################################################################
	# sign-in

	def load_login(self):
		data = self.cp.load_cached_data(LOGIN_FILE)
		self.login = data if isinstance(data, dict) and data.get('access_token') else {}

	def save_login(self):
		self.cp.save_cached_data(LOGIN_FILE, self.login or None)

	def logged_in(self):
		return bool(self.login.get('access_token'))

	def user_name(self):
		return self.login.get('user_name') or ''

	def sign_out(self):
		self.login = {}
		self.save_login()

	def _auth_post(self, path, data):
		response = self.req_session.post(AUTH_URL + path, data=data, timeout=TIMEOUT)
		try:
			result = response.json()
		except Exception:
			result = {}
		return response.status_code, (result if isinstance(result, dict) else {})

	def request_device_code(self):
		"""Starts the sign-in by code. Returns {'device_code', 'user_code', 'verification_uri', 'interval', 'expires_in'}."""
		status, result = self._auth_post('/device', {'client_id': TV_CLIENT_ID, 'scopes': LOGIN_SCOPES})
		if status != 200 or not result.get('device_code') or not result.get('user_code'):
			raise TwitchError(result.get('message') or 'HTTP %d' % status)
		return result

	def poll_device_code(self, device_code):
		"""One check whether the code was confirmed. Returns True when signed in, False when still waiting."""
		status, result = self._auth_post('/token', {
			'client_id': TV_CLIENT_ID,
			'scopes': LOGIN_SCOPES,
			'device_code': device_code,
			'grant_type': 'urn:ietf:params:oauth:grant-type:device_code',
		})

		if status == 200 and result.get('access_token'):
			self.login = {'access_token': result['access_token'], 'refresh_token': result.get('refresh_token') or ''}
			try:
				user = self.gql('query{ currentUser{ id login displayName } }').get('currentUser') or {}
				self.login['user_name'] = user.get('displayName') or user.get('login') or ''
				self.login['user_id'] = user.get('id') or ''
			except Exception as e:
				self.cp.log_error('Twitch: account name not loaded: %s' % e)
			self.save_login()
			return True

		if 'pending' in (result.get('message') or '').lower():
			return False

		raise TwitchError(result.get('message') or 'HTTP %d' % status)

	def _refresh_login(self):
		"""Asks for a new access token. Returns False when the sign-in can't be renewed."""
		if not self.login.get('refresh_token'):
			return False

		status, result = self._auth_post('/token', {
			'client_id': TV_CLIENT_ID,
			'grant_type': 'refresh_token',
			'refresh_token': self.login['refresh_token'],
		})
		if status != 200 or not result.get('access_token'):
			self.cp.log_error('Twitch: sign-in was not renewed (HTTP %d %s)' % (status, result.get('message') or ''))
			return False

		self.login['access_token'] = result['access_token']
		if result.get('refresh_token'):
			self.login['refresh_token'] = result['refresh_token']
		self.save_login()
		return True

	def _token_params(self):
		return TV_TOKEN_PARAMS if self.logged_in() else TOKEN_PARAMS

	# ##############################################################################################################

	def _headers(self):
		headers = {
			'Client-ID': CLIENT_ID,
			'Content-Type': 'text/plain;charset=UTF-8',
			'Accept': '*/*',
			# names of the categories are translated by the server
			'Accept-Language': self.cp.get_lang_code(),
		}

		if self.logged_in():
			headers['Client-ID'] = TV_CLIENT_ID
			headers['Authorization'] = 'OAuth %s' % self.login['access_token']
		else:
			headers['Origin'] = 'https://www.twitch.tv'
			headers['Referer'] = 'https://www.twitch.tv/'

		return headers

	def gql(self, query, variables=None):
		"""Runs a query. Returns its data - also when only a part of the fields failed."""
		body = json.dumps({'query': query, 'variables': variables or {}})
		response = self.req_session.post(GQL_URL, data=body.encode('utf-8'), headers=self._headers(), timeout=TIMEOUT)

		if response.status_code == 401 and self.logged_in():
			# the access token expired - renew it once, otherwise the sign-in is over
			if not self._refresh_login():
				self.sign_out()
				raise TwitchLoginError('sign-in expired')
			response = self.req_session.post(GQL_URL, data=body.encode('utf-8'), headers=self._headers(), timeout=TIMEOUT)
			if response.status_code == 401:
				self.sign_out()
				raise TwitchLoginError('sign-in expired')

		try:
			result = response.json()
		except Exception:
			raise TwitchError('HTTP %d' % response.status_code)

		data = result.get('data') if isinstance(result, dict) else None
		errors = result.get('errors') if isinstance(result, dict) else None

		if errors:
			messages = ', '.join('%s' % (e.get('message'),) for e in errors if isinstance(e, dict))
			if not isinstance(data, dict) or not any(v is not None for v in data.values()):
				raise TwitchError(messages or 'HTTP %d' % response.status_code)
			self.cp.log_error('Twitch: part of the answer is missing: %s' % messages)

		if not isinstance(data, dict):
			raise TwitchError(result.get('message') if isinstance(result, dict) and result.get('message') else 'HTTP %d' % response.status_code)

		return data

	# ##############################################################################################################
	# lists

	def get_streams(self, cursor=None, languages=None, game=None):
		"""Live streams by the number of viewers - all, or of one category. Returns (streams, next cursor)."""
		options = _languages(languages)
		args = 'first:$n, after:$a' + (', ' + options if options else '')
		variables = {'n': PAGE_SIZE, 'a': cursor}

		if game:
			variables['g'] = game
			data = self.gql('query($n:Int!,$a:Cursor,$g:String!){ game(name:$g){ streams(%s){ edges{ cursor node{ %s } } pageInfo{hasNextPage} } } }' % (args, STREAM_FIELDS), variables)
			conn = (data.get('game') or {}).get('streams')
		else:
			data = self.gql('query($n:Int!,$a:Cursor){ streams(%s){ edges{ cursor node{ %s } } pageInfo{hasNextPage} } }' % (args, STREAM_FIELDS), variables)
			conn = data.get('streams')

		nodes, cursor, has_next = _edges(conn)
		return nodes, (cursor if has_next else None)

	def get_games(self, cursor=None):
		"""Categories by the number of viewers. Returns (games, next cursor)."""
		data = self.gql('query($n:Int!,$a:Cursor){ games(first:$n, after:$a){ edges{ cursor node{ %s } } pageInfo{hasNextPage} } }' % GAME_FIELDS,
		                {'n': PAGE_SIZE, 'a': cursor})
		nodes, cursor, has_next = _edges(data.get('games'))
		return nodes, (cursor if has_next else None)

	def get_user(self, login):
		data = self.gql('query($l:String!){ user(login:$l){ %s } }' % USER_FIELDS, {'l': login})
		return data.get('user')

	def get_users(self, logins):
		"""Channels by their login names, in the given order. Unknown names are left out."""
		logins = [l for l in logins if l]
		if not logins:
			return []

		found = {}
		# the server limits the number of names in one request
		for start in range(0, len(logins), 50):
			data = self.gql('query($l:[String!]){ users(logins:$l){ %s } }' % USER_FIELDS, {'l': logins[start:start + 50]})
			for user in data.get('users') or []:
				if isinstance(user, dict) and user.get('login'):
					found[user['login'].lower()] = user

		return [found[l.lower()] for l in logins if l.lower() in found]

	def get_followed(self, cursor=None):
		"""Channels the signed-in account follows. Returns (channels, next cursor)."""
		if not self.login.get('user_id'):
			user = self.gql('query{ currentUser{ id } }').get('currentUser') or {}
			if not user.get('id'):
				raise TwitchLoginError('not signed in')
			self.login['user_id'] = user['id']
			self.save_login()

		params = {'user_id': self.login['user_id'], 'first': 100}
		if cursor:
			params['after'] = cursor

		for attempt in (1, 2):
			response = self.req_session.get(HELIX_URL + '/channels/followed', params=params, timeout=TIMEOUT, headers={
				'Client-Id': TV_CLIENT_ID,
				'Authorization': 'Bearer %s' % self.login.get('access_token'),
			})
			if response.status_code != 401:
				break
			# expired token, or a sign-in from before the addon asked for the permission to read the list
			if attempt == 2 or not self._refresh_login():
				raise TwitchLoginError('followed channels refused')

		try:
			result = response.json()
		except Exception:
			result = {}
		if response.status_code != 200 or not isinstance(result, dict):
			raise TwitchError('HTTP %d' % response.status_code)

		logins = [c.get('broadcaster_login') for c in (result.get('data') or []) if isinstance(c, dict)]
		return self.get_users(logins), (result.get('pagination') or {}).get('cursor') or None

	def get_videos(self, login, cursor=None):
		"""Past broadcasts, highlights and uploads of a channel, newest first. Returns (videos, next cursor)."""
		data = self.gql('query($l:String!,$n:Int!,$a:Cursor){ user(login:$l){ videos(first:$n, after:$a, sort:TIME){ edges{ cursor node{ '
		                'id title lengthSeconds publishedAt viewCount previewThumbnailURL(width:320,height:180) game{displayName} resourceRestriction{type} } } pageInfo{hasNextPage} } } }',
		                {'l': login, 'n': PAGE_SIZE, 'a': cursor})
		nodes, cursor, has_next = _edges((data.get('user') or {}).get('videos'))
		return nodes, (cursor if has_next else None)

	def get_clips(self, login, period='LAST_WEEK'):
		"""Most viewed clips of a channel for the period (LAST_DAY, LAST_WEEK, LAST_MONTH, ALL_TIME)."""
		if period not in ('LAST_DAY', 'LAST_WEEK', 'LAST_MONTH', 'ALL_TIME'):
			period = 'LAST_WEEK'
		data = self.gql('query($l:String!){ user(login:$l){ clips(first:50, criteria:{period:%s}){ edges{ node{ '
		                'slug title durationSeconds viewCount thumbnailURL createdAt game{displayName} } } } } }' % period, {'l': login})
		return _edges((data.get('user') or {}).get('clips'))[0]

	def search(self, keyword):
		"""Returns (channels, games, streams). Channels: suggestions of the search box first, then the rest by followers."""
		data = self.gql('query($q:String!){ '
		                'searchSuggestions(queryFragment:$q){ edges{ node{ content{ __typename ... on SearchSuggestionChannel{ login } } } } } '
		                'searchUsers(userQuery:$q, first:25){ edges{ node{ %s } } } '
		                'searchCategories(query:$q, first:15){ edges{ node{ %s } } } '
		                'searchStreams(userQuery:$q, first:20){ edges{ node{ %s } } } }' % (USER_FIELDS, GAME_FIELDS, STREAM_FIELDS), {'q': keyword})

		suggested = []
		for node in _edges(data.get('searchSuggestions'))[0]:
			login = (node.get('content') or {}).get('login')
			if login and login not in suggested:
				suggested.append(login)

		users = _edges(data.get('searchUsers'))[0]
		users.sort(key=lambda u: (u.get('followers') or {}).get('totalCount') or 0, reverse=True)

		channels = []
		seen = set()
		try:
			channels = self.get_users(suggested)
		except Exception as e:
			self.cp.log_error('Twitch: search suggestions not loaded: %s' % e)
		seen.update(c['login'].lower() for c in channels)
		for user in users:
			if user.get('login') and user['login'].lower() not in seen:
				seen.add(user['login'].lower())
				channels.append(user)

		return channels, _edges(data.get('searchCategories'))[0], _edges(data.get('searchStreams'))[0]

	# ##############################################################################################################
	# playback

	@staticmethod
	def _usher_query(token):
		return ('allow_source=true&allow_audio_only=true&p=%d&player=twitchweb&playlist_include_framerate=true&sig=%s&token=%s'
		        % (random.randint(1000000, 9999999), token['signature'], quote(token['value'].encode('utf-8'), safe='')))

	def _token(self, data, name):
		token = data.get(name)
		if not isinstance(token, dict) or not token.get('value') or not token.get('signature'):
			raise TwitchError('no playback token')
		return token

	def get_live_url(self, login):
		"""Address of the master playlist of a live stream."""
		login = login.lower()
		data = self.gql('query($l:String!){ streamPlaybackAccessToken(channelName:$l, params:%s){ value signature } }' % self._token_params(), {'l': login})
		return '%s/api/channel/hls/%s.m3u8?%s' % (USHER_URL, quote(login.encode('utf-8'), safe=''), self._usher_query(self._token(data, 'streamPlaybackAccessToken')))

	def get_video_url(self, video_id):
		"""Address of the master playlist of a past broadcast."""
		video_id = '%s' % (video_id,)
		data = self.gql('query($i:ID!){ videoPlaybackAccessToken(id:$i, params:%s){ value signature } }' % self._token_params(), {'i': video_id})
		return '%s/vod/%s.m3u8?%s' % (USHER_URL, quote(video_id, safe=''), self._usher_query(self._token(data, 'videoPlaybackAccessToken')))

	def get_clip_urls(self, slug):
		"""Clips are plain mp4 files - returns [{'quality': '1080', 'fps': 60, 'url': ...}] from the best one."""
		data = self.gql('query($s:ID!){ clip(slug:$s){ playbackAccessToken(params:%s){ signature value } videoQualities{ quality frameRate sourceURL } } }' % self._token_params(), {'s': slug})
		clip = data.get('clip')
		if not isinstance(clip, dict):
			raise TwitchError('clip not found')

		token = self._token(clip, 'playbackAccessToken')
		ret = []
		for q in clip.get('videoQualities') or []:
			if isinstance(q, dict) and q.get('sourceURL'):
				ret.append({
					'quality': '%s' % (q.get('quality') or '',),
					'fps': int(round(q.get('frameRate') or 0)),
					'url': '%s%ssig=%s&token=%s' % (q['sourceURL'], '&' if '?' in q['sourceURL'] else '?', token['signature'], quote(token['value'].encode('utf-8'), safe='')),
				})
		return ret
