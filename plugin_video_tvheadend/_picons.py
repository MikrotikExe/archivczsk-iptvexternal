# -*- coding: utf-8 -*-
from __future__ import absolute_import, unicode_literals

import os
import io
import re
import time
import threading

from ._common import pstate_of
from tools_archivczsk.contentprovider.exception import AddonErrorException

# PIL is optional - used only for icon conversion
try:
	from PIL import Image as _PIL_Image
	_PIL_OK = True
except Exception:
	_PIL_OK = False

try:
	import queue as _queue_mod
except ImportError:
	try:
		import Queue as _queue_mod
	except ImportError:
		_queue_mod = None


# --------------------------------------------------------------------------
_PICON_TTL_DAYS = 7
# the stamps are in the persistent data dir of the configuration profile (pstate_of(self.cp))
_PICON_MAX_WORKERS = 2        # the images are converted by the CPU, more threads block the GUI
# EARLY-ABORT against OOM on weak boxes.
# When the server has NO imagecache picons at all (e.g. a misconfigured TVH
# returning 404 for everything), the code would go over the network for all
# channels although none exists. On a box with little RAM this, together with
# loading channels/EPG, exhausts the memory -> the kernel kills enigma2.
# Solution: when _PICON_EARLY_ABORT_404 x404 arrive and 0 successful downloads,
# the server clearly has no picons -> cancel the rest and mark them in the 404 cache.
_PICON_EARLY_ABORT_404 = 30
_picon_worker_lock = threading.Lock()


# NEGATIVE CACHE for 404 picons.
# Some TVH channels have icon_public_url='imagecache/NNNN'
# for which TVH itself returns 404 (broken upstream icon, lazy-load failed,
# etc.). Retrying them on every login()/refresh generated log spam and
# unnecessary load on the TVH server.
# URLs that returned 404 are not requested again for 1 hour. After an hour
# one attempt is made (the channel may have been fixed meanwhile),
# on another 404 -> another quiet hour. The cache is module-level and lives
# while the plugin runs (i.e. until an E2 restart).
_PICON_404_CACHE = {}     # url -> timestamp of the first 404
_PICON_404_LOCK = threading.Lock()
_PICON_404_TTL = 3600     # 1 hour

def _picon_url_in_404_cache(url):
	"""Is this URL in the negative cache and still valid?"""
	if not url:
		return False
	with _PICON_404_LOCK:
		ts = _PICON_404_CACHE.get(url)
		if ts is None:
			return False
		now = int(time.time())
		if (now - ts) >= _PICON_404_TTL:
			# expired - delete and allow another attempt
			_PICON_404_CACHE.pop(url, None)
			return False
		return True

def _picon_mark_404(url):
	"""Records that the URL returned 404."""
	if not url:
		return
	with _PICON_404_LOCK:
		_PICON_404_CACHE[url] = int(time.time())

def _picon_404_count():
	"""Number of actively cached 404 URLs (for status / diagnostics)."""
	with _PICON_404_LOCK:
		return len(_PICON_404_CACHE)

def _picon_404_clear():
	"""Manually clears the 404 cache (user Settings menu)."""
	with _PICON_404_LOCK:
		_PICON_404_CACHE.clear()


class TvhPiconMixin(object):
	"""Picons/images for the Tvheadend class: imagecache ID, local paths,
	async download to the /tmp cache (worker + 404 negative cache + early-abort),
	building icon URLs and image download/conversion (PIL optional).
	Delegates to _apply_auth_to_session/_timeout/_url (core), _url_with_creds
	(STREAM mixin), get_channels (DATA mixin) via MRO."""

	def _sanitize_filename(self, s):
		s = s or ''
		s = re.sub(r'[^a-zA-Z0-9_.-]+', '_', s)
		return s[:80]

	def _imagecache_id(self, icon_public_url):
		"""Returns the clean ID from imagecache/ID (without extension), or None."""
		ipu = (icon_public_url or '').strip().lstrip('/')
		if not ipu.startswith('imagecache/'):
			return None
		idpart = ipu.split('/', 1)[1].split('?', 1)[0].strip()
		if not idpart:
			return None
		for e in ('.png', '.jpg', '.jpeg'):
			if idpart.lower().endswith(e):
				idpart = idpart[:-len(e)]
				break
		return self._sanitize_filename(idpart) or None

	def _picon_local_path(self, icon_public_url):
		"""
		Returns the local path for the given icon.
		For imagecache/* looks for an existing file in the .png and .jpg variant.
		"""
		cid = self._imagecache_id(icon_public_url)
		if cid:
			# prefer an existing file (regardless of the extension)
			for ext in ('.png', '.jpg'):
				p = os.path.join(self._img_cache_dir, 'imagecache_%s%s' % (cid, ext))
				try:
					if os.path.isfile(p) and os.path.getsize(p) > 0:
						return p
				except Exception:
					pass
			# default - PNG (converted when PIL is available, otherwise saved as-is)
			return os.path.join(self._img_cache_dir, 'imagecache_%s.png' % cid)
		key = self._sanitize_filename((icon_public_url or '').replace('/', '_'))
		return os.path.join(self._img_cache_dir, '%s.png' % (key or 'img'))

	def init_picons_async(self):
		"""
		Starts the icon download in the background (daemon thread).
		Called from login() - not from __init__ - so it doesn't block the GUI on start.
		"""
		t = threading.Thread(target=self._init_picons_worker)
		t.daemon = True
		t.start()

	def _log_picon(self, msg):
		"""Logs via the framework self.cp.log_info(), which goes to
		/tmp/archivCZSK.log.
		Follow with: grep '\\[Tvheadend.picons\\]' /tmp/archivCZSK.log
		"""
		try:
			cp = getattr(self, 'cp', None)
			if cp is not None and hasattr(cp, 'log_info'):
				cp.log_debug('[Tvheadend.picons] ' + str(msg))
		except Exception:
			pass

	def _init_picons_worker(self):
		# one worker per profile, the profiles wait for each other
		if getattr(self, '_picon_worker_running', False):
			return
		self._picon_worker_running = True
		try:
			with _picon_worker_lock:
				if not getattr(self.cp, 'closed', False):
					self._init_picons_worker_inner()
		finally:
			self._picon_worker_running = False

	def _init_picons_worker_inner(self):
		try:
			now = int(time.time())
			ttl = int(_PICON_TTL_DAYS) * 24 * 3600

			cache_has_files = False
			cached_imagecache_count = 0
			try:
				if os.path.isdir(self._img_cache_dir):
					for f in os.listdir(self._img_cache_dir):
						if f.startswith('imagecache_') and not f.endswith('.tmp'):
							cached_imagecache_count += 1
					cache_has_files = cached_imagecache_count > 0
			except Exception:
				pass

			last = 0
			if cache_has_files:
				try:
					last = int(os.path.getmtime(pstate_of(self.cp).picon_stamp))
				except Exception:
					pass

			# The stamp is invalid when the picon dir is empty - e.g. after a reinstall
			picon_dir_empty = True
			for pd in ('/usr/share/enigma2/picon', '/media/hdd/picon', '/media/usb/picon'):
				try:
					if os.path.isdir(pd):
						if len([f for f in os.listdir(pd) if f.endswith('.png')]) > 0:
							picon_dir_empty = False
							break
				except Exception:
					pass

			# Stamp for copying - delete when the picon dir is empty
			_PICON_COPY_STAMP = pstate_of(self.cp).picon_copy_stamp
			if picon_dir_empty:
				try:
					if os.path.isfile(_PICON_COPY_STAMP):
						os.remove(_PICON_COPY_STAMP)
						self._log_picon('Picon dir empty – removed copy stamp')
				except Exception:
					pass

			# compare the number of cached files with the number of channels that have
			# an imagecache icon. When expected is significantly bigger than have, it means:
			#  a) TVH added new channels since the last download
			#  b) cached files were deleted manually from /tmp
			# In both cases ignore the TTL stamp and start the download.
			channels_preview = None
			try:
				channels_preview = self.get_channels()
			except Exception:
				channels_preview = None

			expected_count = 0
			expected_404_known = 0  # how many of "expected" are in the 404 cache
			if channels_preview is not None:
				try:
					icons_seen = set()
					for ch in channels_preview:
						ipu = (ch.get('icon_public_url') or '').lstrip('/')
						# several channels can share one image
						if ipu.startswith('imagecache/') and ipu not in icons_seen:
							icons_seen.add(ipu)
							expected_count += 1
							if _picon_url_in_404_cache(ch.get('icon_public_url') or ''):
								expected_404_known += 1
				except Exception:
					expected_count = 0
					expected_404_known = 0

			# reachable expected = without the permanent 404s.
			# Without this, broken icons would trigger the "force download"
			# on every login() forever.
			effective_expected = expected_count - expected_404_known

			# "we have enough" ratio - 5% tolerance for races
			significantly_missing = (
				effective_expected > 0 and
				cached_imagecache_count < int(effective_expected * 0.95)
			)
			if significantly_missing:
				self._log_picon(
					'Cache incomplete: expected=%d (known-404=%d, effective=%d) '
					'have=%d — forcing download (ignoring TTL stamp)' %
					(expected_count, expected_404_known, effective_expected,
					 cached_imagecache_count))
				# delete the stamp -> the next part detects fresh required
				last = 0
			elif expected_404_known > 0:
				self._log_picon('Note: %d channels have known-broken icons '
				                '(in 404 cache) — will retry after 1h' %
				                expected_404_known)

			if last and (now - last) < ttl and cache_has_files and not picon_dir_empty and not significantly_missing:
				self._log_picon('Picon cache is fresh (last=%d, ttl=%d), skipping' % (last, ttl))
				return

			self._log_picon('Starting picon download (cache_has_files=%s, last=%d, '
			                'expected=%d, effective=%d, have=%d)' %
			                (cache_has_files, last, expected_count,
			                 effective_expected, cached_imagecache_count))

			try:
				if not os.path.isdir(self._img_cache_dir):
					os.makedirs(self._img_cache_dir)
			except Exception:
				pass

			# reuse the channels loaded above
			channels = channels_preview
			if channels is None:
				try:
					channels = self.get_channels()
				except Exception as e:
					self._log_picon('get_channels failed: %s' % e)
					return

			jobs = []
			job_files = set()
			skipped = 0
			no_icon = 0
			pre_404_skipped = 0  # channels skipped thanks to the 404 cache
			for ch in channels:
				icon = ch.get('icon_public_url') or ''
				if not icon:
					no_icon += 1
					continue
				if not icon.lstrip('/').startswith('imagecache/'):
					continue
				dst = self._picon_local_path(icon)
				if not dst:
					continue
				try:
					if os.path.isfile(dst) and os.path.getsize(dst) > 0:
						skipped += 1
						continue
				except Exception:
					pass
				# when it's in the 404 cache, don't even try it
				if _picon_url_in_404_cache(icon):
					pre_404_skipped += 1
					continue
				if dst in job_files:
					continue
				job_files.add(dst)
				jobs.append((icon, dst))

			self._log_picon('Channels: %d, no_icon: %d, cached: %d, '
			                'skipped_404_cache: %d, to_download: %d' % (
				len(channels), no_icon, skipped, pre_404_skipped, len(jobs)))

			if not jobs:
				self._write_stamp(pstate_of(self.cp).picon_stamp, now)
				self._log_picon('Nothing to download, stamp updated')
				return

			ok_count = [0]
			err_count = [0]
			err_404_count = [0]  # track 404 separately
			# when picons are already downloaded in the /tmp cache, the server
			# obviously provides them and the early-abort (meant for a server WITHOUT picons)
			# must not apply - see _maybe_trigger_abort below.
			cached_ok_before = skipped > 0
			# early-abort state
			aborted_count = [0]            # how many jobs were skipped after the abort
			abort_event = threading.Event()  # set() => the server has no picons, stop
			# Per thread only the first 5 FAILs are logged, the rest only counted
			_LOG_FAIL_LIMIT = 5
			err_log_lock = threading.Lock()

			def _maybe_trigger_abort():
				# Called UNDER err_log_lock.
				# Condition: no successful download + enough 404s => the server
				# obviously has no imagecache picons, no point trying the rest.
				# Files already in the cache count as successes too - when the server
				# has picons and only a few broken ones are left, the early-abort must not
				# kick in and mark untried channels as 404.
				if cached_ok_before:
					return
				if (not abort_event.is_set()
						and ok_count[0] == 0
						and err_404_count[0] >= _PICON_EARLY_ABORT_404):
					abort_event.set()
					self._log_picon(
						'EARLY-ABORT: %dx404 and 0 successful - the server has no '
						'imagecache picons, cancelling the rest of the download '
						'(protection against overload/OOM on weak boxes)'
						% err_404_count[0])

			def _record_fail(icon, exc):
				err_count[0] += 1
				msg = str(exc) or ''
				# a negative-cache miss because of 404 looks like this:
				if '404' in msg or 'in 404 negative cache' in msg:
					err_404_count[0] += 1
					# record in the negative cache from outside too (safety net,
					# _download_image does it already, but with the 'in 404 negative cache'
					# exception _download_image isn't reached at all)
					_picon_mark_404(icon)
				with err_log_lock:
					if err_count[0] <= _LOG_FAIL_LIMIT:
						self._log_picon('FAIL %s: %s' % (icon, exc))
					elif err_count[0] == _LOG_FAIL_LIMIT + 1:
						self._log_picon('... (suppressing further per-file '
						                'FAIL logs; summary at end)')
					# evaluate whether the whole batch must be aborted
					_maybe_trigger_abort()

			if _queue_mod is None:
				for icon, dst in jobs:
					# after the abort only mark the rest as 404 and skip
					if abort_event.is_set():
						_picon_mark_404(icon)
						aborted_count[0] += 1
						continue
					try:
						self._download_image(icon, dst)
						ok_count[0] += 1
					except Exception as e:
						_record_fail(icon, e)
			else:
				q = _queue_mod.Queue()
				for item in jobs:
					q.put(item)

				workers = max(1, min(_PICON_MAX_WORKERS, len(jobs), 12))

				def _worker():
					sess = self.cp.get_requests_session()
					self._apply_auth_to_session(sess)
					while True:
						# after an early-abort the rest of the queue is only
						# drained (mark 404 + task_done) without downloading,
						# otherwise q.join() would hang.
						if getattr(self.cp, 'closed', False):
							abort_event.set()
						if abort_event.is_set():
							while True:
								try:
									icon, dst = q.get_nowait()
								except Exception:
									return
								try:
									_picon_mark_404(icon)
									aborted_count[0] += 1
								finally:
									try:
										q.task_done()
									except Exception:
										pass
						try:
							icon, dst = q.get_nowait()
						except Exception:
							return
						try:
							self._download_image(icon, dst, session=sess)
							ok_count[0] += 1
						except Exception as e:
							_record_fail(icon, e)
						finally:
							try:
								q.task_done()
							except Exception:
								pass

				for _ in range(workers):
					t = threading.Thread(target=_worker)
					t.daemon = True
					t.start()
				try:
					q.join()
				except Exception:
					pass

			self._write_stamp(pstate_of(self.cp).picon_stamp, now)
			# summary split into 404 vs others
			# + aborted (skipped after the early-abort)
			other_err = err_count[0] - err_404_count[0]
			self._log_picon('Done: ok=%d, err=%d (404=%d, other=%d), aborted=%d. '
			                '404 cache size: %d' %
			                (ok_count[0], err_count[0], err_404_count[0],
			                 other_err, aborted_count[0], _picon_404_count()))
		except Exception as e:
			self._log_picon('Worker exception: %s' % e)

	@staticmethod
	def _write_stamp(path, now):
		try:
			with open(path, 'w') as f:
				f.write(str(now))
		except Exception:
			pass

	def make_icon_url(self, icon_public_url):
		"""
		Returns the local path to the icon (from the /tmp cache) or an HTTP URL.

		NEVER blocks on a network download - that would freeze the GUI when rendering
		the channel list. When the file isn't in the cache, returns the direct HTTP URL with credentials
		(ArchivCZSK can display it). The download to the cache runs async via init_picons_async().
		"""
		if not icon_public_url:
			return None
		if icon_public_url.startswith('file://'):
			return icon_public_url.replace('file://', '')
		if icon_public_url.startswith(('http://', 'https://', 'picon://')):
			return icon_public_url

		# Check the local cache (when the async worker already downloaded it)
		dst = self._picon_local_path(icon_public_url)
		try:
			if dst and os.path.isfile(dst) and os.path.getsize(dst) > 0:
				return dst
		except Exception:
			pass

		# Fallback: direct HTTP URL with credentials - no blocking download
		return self._url_with_creds(self._url(icon_public_url))

	def make_icon_http_url(self, icon_public_url):
		"""Returns the absolute HTTP URL for icon_public_url (for EPG/bouquet export)."""
		if not icon_public_url:
			return None
		if icon_public_url.startswith('file://'):
			return None
		if icon_public_url.startswith(('http://', 'https://', 'picon://')):
			return self._url_with_creds(icon_public_url)
		return self._url_with_creds(self._url(icon_public_url))

	def _candidate_image_paths(self, icon_public_url):
		"""
		Returns a list of possible relative paths for the imagecache.
		The TVH imagecache works WITHOUT an extension: imagecache/1644 returns PNG.
		The .png/.jpg extensions are tried only as a fallback.
		"""
		ipu = (icon_public_url or '').strip().lstrip('/')
		if not ipu:
			return []

		# Remove the query string for the comparison
		ipu_clean = ipu.split('?', 1)[0]

		cands = []

		if ipu_clean.startswith('imagecache/'):
			idpart = ipu_clean.split('/', 1)[1].strip()
			# Check whether it already has an extension
			has_ext = any(idpart.lower().endswith(e) for e in ('.png', '.jpg', '.jpeg'))

			if has_ext:
				# Has an extension - try with and without it
				cands.append(ipu_clean)
				base_id = idpart
				for e in ('.png', '.jpg', '.jpeg'):
					if base_id.lower().endswith(e):
						base_id = base_id[:-len(e)]
						break
				cands.append('imagecache/%s' % base_id)
			else:
				# Without an extension - try directly (TVH handles it), then with extensions
				cands.append(ipu_clean)          # imagecache/1644 <- works on TVH
				cands.append('%s.png' % ipu_clean)  # imagecache/1644.png
				# .jpg not needed - TVH always returns PNG from the imagecache
		else:
			cands.append(ipu_clean)

		# When it had a query string, add it without it too
		if '?' in ipu and ipu_clean not in cands:
			cands.append(ipu_clean)

		# Deduplication
		seen = set()
		out = []
		for p in cands:
			if p and p not in seen:
				seen.add(p)
				out.append(p)
		return out

	@staticmethod
	def _ctype_to_ext(ctype):
		"""Content-Type -> file extension."""
		ctype = (ctype or '').lower().split(';')[0].strip()
		if 'jpeg' in ctype or 'jpg' in ctype:
			return '.jpg'
		if 'png' in ctype:
			return '.png'
		if 'gif' in ctype:
			return '.gif'
		if 'svg' in ctype:
			return '.svg'
		if 'webp' in ctype:
			return '.webp'
		return '.png'  # default

	@staticmethod
	def _sniff_ext(data):
		"""Detects the format from magic bytes (first 16 bytes)."""
		if data[:8] == b'\x89PNG\r\n\x1a\n':
			return '.png'
		if data[:3] == b'\xff\xd8\xff':
			return '.jpg'
		if data[:6] in (b'GIF87a', b'GIF89a'):
			return '.gif'
		if data[:4] == b'RIFF' and data[8:12] == b'WEBP':
			return '.webp'
		if data[:5] in (b'<?xml', b'<svg ') or b'<svg' in data[:64]:
			return '.svg'
		return None  # unknown

	def _download_image(self, icon_public_url, dst_path, session=None):
		"""
		Downloads an image and saves it to dst_path.

		Key logic:
		1. check the negative cache - when we recently (< 1h) got
		   404 for this URL, don't even try and raise right away (protects the TVH server
		   from unnecessary requests + removes log spam for permanently
		   missing imagecache entries).
		2. Detects the real format from Content-Type + magic bytes
		3. When PIL is available -> converts to RGBA PNG (transparency!)
		4. Without PIL -> saves with the correct extension (NEVER JPEG as .png)
		5. dst_path may change (when the real extension != requested)
		   -> returns the real path of the saved file
		"""
		if not icon_public_url or not dst_path:
			raise AddonErrorException("Missing icon_public_url/dst_path")

		# short path via the negative cache
		if _picon_url_in_404_cache(icon_public_url):
			raise AddonErrorException("Image %s in 404 negative cache (skipped)"
			                           % icon_public_url)

		sess = session if session is not None else self.req
		if session is None:
			self._apply_auth_to_session()

		dst_dir = os.path.dirname(dst_path)
		if dst_dir:
			try:
				if not os.path.isdir(dst_dir):
					os.makedirs(dst_dir)
			except Exception:
				pass

		last_err = None
		got_404_on_all_candidates = True  # track whether ALL variants failed with 404
		for rel in self._candidate_image_paths(icon_public_url):
			url = self._url(rel)
			# Retry on temporary errors (5xx, timeout) - max 3 attempts
			r = None
			for attempt in range(3):
				try:
					r = sess.get(url, timeout=self._timeout(), stream=True)
					break  # success
				except Exception as e:
					last_err = e
					if attempt < 2:
						time.sleep(0.5 * (attempt + 1))
						continue
			if r is None:
				got_404_on_all_candidates = False  # network failure, not 404
				continue
			if r.status_code == 404:
				# 404 = the image doesn't exist, no point retrying
				last_err = Exception("HTTP 404 for %s" % url)
				continue
			# Here we got a non-404 response (200, 500, anything)
			got_404_on_all_candidates = False
			if r.status_code >= 500:
				# 5xx = temporary server error, try again
				for attempt in range(2):
					time.sleep(1.0 * (attempt + 1))
					try:
						r = sess.get(url, timeout=self._timeout(), stream=True)
						if r.status_code == 200:
							break
					except Exception as e:
						last_err = e
			if r.status_code != 200:
				last_err = Exception("HTTP %s for %s" % (r.status_code, url))
				continue
			ctype = (r.headers.get('Content-Type') or '').lower()
			if ctype and not ctype.startswith('image/'):
				last_err = Exception("Not an image: %s" % ctype)
				continue

			# Read the whole content into memory (icons are small, typically <50KB)
			try:
				raw = r.content
			except Exception as e:
				last_err = e
				continue

			if not raw:
				last_err = Exception("Empty response for %s" % url)
				continue

			# Detect the real format
			real_ext = self._sniff_ext(raw[:16])
			if real_ext is None:
				real_ext = self._ctype_to_ext(ctype)

			# --- PIL available: convert to RGBA PNG -> transparency in Enigma2 ---
			if _PIL_OK:
				try:
					img = _PIL_Image.open(io.BytesIO(raw))
					# Keep the transparency: RGBA or P (palette with transparency)
					if img.mode == 'P' and 'transparency' in img.info:
						img = img.convert('RGBA')
					elif img.mode not in ('RGBA', 'LA'):
						img = img.convert('RGBA')
					# Always save as PNG (transparency!)
					final_path = dst_path if dst_path.lower().endswith('.png') else (
						os.path.splitext(dst_path)[0] + '.png'
					)
					tmp = final_path + '.tmp'
					img.save(tmp, format='PNG', optimize=False)
					try:
						if os.path.exists(final_path):
							os.remove(final_path)
					except Exception:
						pass
					os.rename(tmp, final_path)
					return final_path
				except Exception as e:
					last_err = e
					# PIL failed -> fallback to a raw save

			# --- Without PIL: save raw bytes with the CORRECT extension ---
			# NEVER save JPEG content into a .png file!
			final_path = dst_path
			dst_base = os.path.splitext(dst_path)[0]
			if real_ext and not dst_path.lower().endswith(real_ext):
				final_path = dst_base + real_ext
				# When an old .png with wrong content exists, delete it
				if final_path != dst_path:
					try:
						if os.path.exists(dst_path):
							os.remove(dst_path)
					except Exception:
						pass

			tmp = final_path + '.tmp'
			try:
				with open(tmp, 'wb') as f:
					f.write(raw)
				try:
					if os.path.exists(final_path):
						os.remove(final_path)
				except Exception:
					pass
				os.rename(tmp, final_path)
				return final_path
			except Exception as e:
				last_err = e
				try:
					os.remove(tmp)
				except Exception:
					pass
				continue

		# when all variants returned 404, write to the negative cache
		# so it isn't repeated for the next hour (log spam for
		# channels whose icon_public_url is permanently broken on the TVH side).
		if got_404_on_all_candidates:
			_picon_mark_404(icon_public_url)

		raise AddonErrorException("Image download failed: %s" % (str(last_err) if last_err else "unknown"))
