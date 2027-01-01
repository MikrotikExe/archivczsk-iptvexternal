# -*- coding: utf-8 -*-
"""
htsp.py - HTSP client for Tvheadend (port 9982), metadata ONLY.

Part of plugin_video_tvheadend. Provides:
  - HTSP handshake + SHA1 digest auth
  - HTSMSG binary serialization
    - loading of channels, tags, EPG, DVR via enableAsyncMetadata

Streaming via HTSP (subscribe -> MPEG-TS mux -> local proxy) is NOT here - it
was removed, because exteplayer3 has no demuxer API like Kodi pvr.hts. In HTSP
mode too, live and DVR go through the HTTP endpoints on 9981 (see
_stream_urls.py).

Verified: VU+ Uno4K SE, OpenATV, Python 3.13, HTSP v44.
Py2/Py3 compatible.
"""
import socket
import struct
import binascii
import hashlib
import time

HTSP_PROTO_VERSION = 35
HMF_MAP=1; HMF_S64=2; HMF_STR=3; HMF_BIN=4; HMF_LIST=5; HMF_DBL=6; HMF_BOOL=7; HMF_UUID=8


def _to_bytes(s):
	return s if isinstance(s, bytes) else s.encode('utf-8')


# py2: `bytes` is `str`, so a native string can't be told from binary data by its
# type - strings are sent as HMF_STR and binary values are passed as bytearray.
# (Previously every py2 string, including "method", went out as HMF_BIN and the
# server didn't understand the request.) `long` covers big py2 integers.
_PY2 = bytes is str
_TEXT = type(u'')
try:
	_INT = (int, long)  # noqa: F821 - py2 only
except NameError:
	_INT = (int,)


# ---- HTSMSG (the same as in the diagnostics) ----
def _int_min(n):
	if n == 0: return b'\x00'
	out = bytearray()
	v = n
	while v:
		out.append(v & 0xff); v >>= 8
	return bytes(out)

def _ser_field(name, value):
	nb = _to_bytes(name)
	if isinstance(value, bool):
		typ, data = HMF_S64, _int_min(1 if value else 0)
	elif isinstance(value, _INT):
		typ, data = HMF_S64, _int_min(value)
	elif isinstance(value, bytearray):
		typ, data = HMF_BIN, bytes(value)
	elif isinstance(value, bytes) and not _PY2:
		typ, data = HMF_BIN, value
	elif isinstance(value, (bytes, _TEXT)):
		typ, data = HMF_STR, _to_bytes(value)
	elif isinstance(value, dict):
		typ, data = HMF_MAP, _ser_map(value)
	elif isinstance(value, (list, tuple)):
		typ, data = HMF_LIST, b''.join(_ser_field('', v) for v in value)
	else:
		typ, data = HMF_STR, _to_bytes(value)
	return struct.pack('>BBI', typ, len(nb), len(data)) + nb + data

def _ser_map(d):
	return b''.join(_ser_field(k, v) for k, v in d.items())

def serialize(msg):
	body = _ser_map(msg)
	return struct.pack('>I', len(body)) + body

def _bin2int(b):
	n = 0
	for i in range(len(b)-1, -1, -1):
		n = (n << 8) | (b[i] if isinstance(b[i], int) else ord(b[i]))
	return n

def _deser(data, is_list=False):
	res = [] if is_list else {}
	pos = 0; n = len(data)
	while pos + 6 <= n:
		typ = data[pos] if isinstance(data[pos], int) else ord(data[pos])
		nl = data[pos+1] if isinstance(data[pos+1], int) else ord(data[pos+1])
		dl = struct.unpack('>I', data[pos+2:pos+6])[0]
		pos += 6
		name = data[pos:pos+nl]; pos += nl
		pay = data[pos:pos+dl]; pos += dl
		if typ == HMF_STR: val = pay.decode('utf-8','replace')
		elif typ == HMF_BIN: val = pay
		elif typ == HMF_S64: val = _bin2int(pay)
		elif typ == HMF_MAP: val = _deser(pay, False)
		elif typ == HMF_LIST: val = _deser(pay, True)
		# types used by the answers of api(): uuid as a hex string (as in the JSON API)
		elif typ == HMF_UUID: val = binascii.hexlify(pay).decode('ascii')
		elif typ == HMF_BOOL: val = 1 if (len(pay) and _bin2int(pay)) else 0
		elif typ == HMF_DBL: val = struct.unpack('<d', pay)[0] if len(pay) == 8 else 0.0
		else: val = pay
		if is_list: res.append(val)
		else: res[name.decode('utf-8','replace')] = val
	return res

def deserialize(data):
	return _deser(data, False)


class HTSPConnectionLimit(IOError):
	"""The server refused the connection because of the concurrent connection limit
	of the user (Access entry -> "Limit connections").

	Tvheadend answers `authenticate` with the map {noaccess: 1, connlimit: 1} in
	that case and closes the connection. Previously only `noaccess` was tested and
	"HTSP authentication failed" was reported, which looks like a wrong password -
	while the credentials are fine and the server is only busy (typically a live
	stream of the same user is running).
	"""
	pass


# ============================================================
# HTSP client with metadata + auth
# ============================================================
class HTSPClient(object):
	"""HTSP client for Tvheadend. Holds the connection, can load
	channels/EPG/DVR and subscribe to a stream.

	cp = content provider of the addon (for logging via cp.log_info);
	may be None for standalone use.
	"""

	def __init__(self, host, port=9982, user='', pwd='', cp=None, timeout=15):
		self.host = host
		self.port = int(port or 9982)
		self.user = user
		self.pwd = pwd
		self.cp = cp
		self.timeout = timeout
		self.sock = None
		self.challenge = None
		self._seq = 0
		self.server_name = None
		self.server_version = None

	def _log(self, msg):
		try:
			if self.cp is not None and hasattr(self.cp, 'log_info'):
				self.cp.log_info('[Tvheadend.htsp] ' + str(msg))
		except Exception:
			pass

	# ---- connection ----
	def connect(self):
		self.sock = socket.create_connection((self.host, self.port), self.timeout)
		self._hello()
		if not self._auth():
			raise IOError('HTSP authentication failed')
		self._log('connected to %s:%d (HTSP v%s, %s)' % (
			self.host, self.port, self.server_version, self.server_name))

	def close(self):
		if self.sock:
			try: self.sock.close()
			except Exception: pass
			self.sock = None

	def _send(self, method, args=None, with_seq=True):
		msg = dict(args or {})
		msg['method'] = method
		if with_seq:
			self._seq += 1
			msg['seq'] = self._seq
			self.sock.sendall(serialize(msg))
			return self._seq
		self.sock.sendall(serialize(msg))
		return None

	def _recv(self):
		hdr = self._recv_n(4)
		if len(hdr) < 4:
			raise IOError('HTSP connection closed')
		length = struct.unpack('>I', hdr)[0]
		return deserialize(self._recv_n(length))

	def _recv_raw(self):
		"""One message as raw bytes (not decoded)."""
		hdr = self._recv_n(4)
		if len(hdr) < 4:
			raise IOError('HTSP connection closed')
		return self._recv_n(struct.unpack('>I', hdr)[0])

	def api(self, path, args=None, timeout=60):
		"""Call of the Tvheadend JSON API over the HTSP connection (method "api").

		The server runs the same handlers as for /api/<path> with the rights of the HTSP
		user, so grids can be paged, sorted and filtered on the server. Returns the
		response map ({'entries': [...], 'total': N} for grids)."""
		call = {'path': path}
		if args:
			call['args'] = args
		seq = self._send('api', call)
		self.sock.settimeout(timeout)
		m = self._recv_reply(seq)
		if m.get('noaccess'):
			raise IOError('HTSP api %s: access denied' % path)
		if m.get('error'):
			raise IOError('HTSP api %s: %s' % (path, m.get('error')))
		return m.get('response') or {}

	def _recv_reply(self, seq, maxn=400):
		for _ in range(maxn):
			m = self._recv()
			if m.get('seq') == seq:
				return m
		raise IOError('HTSP: no reply for seq=%d' % seq)

	def _recv_n(self, n):
		chunks = []
		left = n
		while left > 0:
			c = self.sock.recv(min(left, 262144))
			if not c:
				break
			chunks.append(c)
			left -= len(c)
		return b''.join(chunks)

	def fetch_events(self, channel_ids, max_days=2, cancelled=None):
		"""EPG of the given channels from now on, asked channel by channel.

		The async metadata stream (enableAsyncMetadata with epg=1) sends the whole DVR
		log before the first event, tens of thousands of messages on a big archive.
		getEvents returns only the events. The short sleep leaves the CPU to the GUI."""
		max_time = int(time.time()) + int(max_days) * 86400
		events = []
		self.sock.settimeout(30)
		for cid in channel_ids:
			if cancelled is not None and cancelled():
				break
			m = self._recv_reply(self._send('getEvents', {'channelId': cid, 'maxTime': max_time}))
			if m.get('noaccess'):
				raise IOError('HTSP getEvents: access denied')
			events.extend(m.get('events') or [])
			time.sleep(0.005)
		self._log('EPG: %d events of %d channels' % (len(events), len(channel_ids)))
		return events

	def _hello(self):
		s = self._send('hello', {
			'htspversion': HTSP_PROTO_VERSION,
			'clientname': 'archivczsk-tvheadend',
			'clientversion': '1.0.2',
		})
		r = self._recv_reply(s)
		self.server_version = r.get('htspversion')
		self.server_name = r.get('servername')
		self.challenge = r.get('challenge')
		return r

	def _auth(self):
		if self.pwd and self.challenge:
			digest = hashlib.sha1(_to_bytes(self.pwd) + self.challenge).digest()
			# bytearray = binary field on both Python versions (see _ser_field)
			s = self._send('authenticate', {'username': self.user, 'digest': bytearray(digest)})
		else:
			s = self._send('authenticate', {'username': self.user})
		reply = self._recv_reply(s)
		if reply.get('connlimit'):
			raise HTSPConnectionLimit(
				'Tvheadend refused the HTSP connection: connlimit - concurrent '
				'connection limit of user %r reached (Access entry -> Limit connections). '
				'The credentials are OK.' % (self.user or ''))
		return not reply.get('noaccess')

	# ---- metadata: channels, tags, EPG, DVR ----
	def fetch_metadata(self, with_epg=False, timeout=None, epg_max_days=2,
	                   channels_only=False, with_dvr=False):
		"""Loads channels, tags, (optionally EPG) and DVR via async metadata.
		Returns a dict: {'channels': [...], 'tags': [...], 'events': [...], 'dvr': [...]}

		CAUTION: with EPG we must not stop at initialSyncCompleted - the EPG events
		(eventAdd) come AFTER it as an async stream. So with with_epg we keep reading
		while events come (with a short idle timeout), otherwise we get 0 or an
		incomplete EPG.

		epg_max_days limits the EPG to N days ahead (otherwise the server keeps the
		WHOLE EPG buffer in RAM). 0 = no limit.

		channels_only=True: fast path for streaming - stop as soon as we have
		channels+tags (before the DVR dump). Use when only the channel list (stream
		URL) is needed, not the archive/EPG.

		with_dvr=False (default): the recordings are not collected. The server sends
		the whole DVR log in the initial sync (tens of thousands of messages on a big
		archive) and a receiver can't decode and hold them - they are skipped without
		decoding, and without EPG the loading stops at the first of them (channels and
		tags come before the DVR dump). The archive is read with api() instead.
		"""
		if timeout is None:
			# the EPG fetch needs more time: the server first sends the whole DVR dump
			# (8000+) and then 16000+ EPG events. 45s wasn't enough.
			timeout = 120 if with_epg else 45
		args = {'epg': 1 if with_epg else 0}
		if with_epg and epg_max_days:
			# epgMaxTime = absolute time (epoch) up to which we want the EPG
			args['epgMaxTime'] = int(time.time()) + epg_max_days * 86400
		self._send('enableAsyncMetadata', args, with_seq=False)
		channels = []; tags = []; events = []; dvr = []
		dvr_skipped = 0
		sync_done = False
		idle_after_sync = 6
		self.sock.settimeout(timeout)
		start = time.time()
		last_event = start
		try:
			while True:
				# global cap
				if time.time() - start > timeout:
					break
				# FAST PATH: when only the channels are wanted (for streaming), stop as
				# soon as we have the channels and the DVR records start to come - HTSP
				# sends channels+tags BEFORE the DVR dump (8000+ = 30s).
				if channels and (dvr or dvr_skipped) and (channels_only or not (with_epg or with_dvr)):
					break
				# after the sync and without EPG we stop right away; with EPG we wait for idle
				if sync_done:
					if not with_epg:
						break
					if time.time() - last_event > idle_after_sync:
						break
				try:
					raw = self._recv_raw()
				except socket.timeout:
					break
				if not with_dvr and (b'dvrEntryAdd' in raw or b'dvrEntryUpdate' in raw):
					dvr_skipped += 1
					continue
				m = deserialize(raw)
				meth = m.get('method')
				if meth == 'channelAdd':
					channels.append(m)
				elif meth == 'tagAdd':
					tags.append(m)
				elif meth == 'eventAdd':
					events.append(m)
					last_event = time.time()
				elif meth == 'dvrEntryAdd':
					dvr.append(m)
				elif meth == 'initialSyncCompleted':
					sync_done = True
					if with_epg:
						# from now on only the EPG stream follows: a silence means its end
						self.sock.settimeout(idle_after_sync)
		finally:
			# IMPORTANT for the server RAM: disable async metadata so the server
			# stops holding/sending the EPG buffer for this connection.
			try:
				self._send('disableAsyncMetadata', {}, with_seq=False)
			except Exception:
				pass
		self._log('metadata (epg=%s): %d channels, %d tags, %d EPG, %d DVR%s' % (
			'yes' if with_epg else 'no',
			len(channels), len(tags), len(events), len(dvr) or dvr_skipped,
			'' if sync_done else (' (stopped before the DVR dump)' if dvr_skipped and not with_epg else ' (sync NOT finished!)')))
		return {'channels': channels, 'tags': tags, 'events': events,
		        'dvr': dvr, '_sync_done': sync_done, '_dvr_skipped': dvr_skipped}

