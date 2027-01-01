# -*- coding: utf-8 -*-
"""
DvrMixin - DVR archive: browsing recordings, categorisation, search,
recently watched and playback of recordings (play_dvr).

The biggest block of the plugin. The mixin is attached to TvheadendContentProvider
via inheritance; self.* is resolved at runtime, mutual method calls
(_add_dvr_entry_item, _dvr_info_labels) stay within this mixin.

Dependencies: _common (dates/cache/normalisation), _watched_history (watch
positions), classifier (classification of recordings into categories/subgenres).

Compatibility: Python 2.7 + Python 3.x
"""

from __future__ import absolute_import, unicode_literals, print_function

import time
from datetime import datetime

from ._common import _date_key_from_ts, _get_dvr_finished_cached, _get_dvr_index_cached, _norm_name, _ts
from ._watched_history import (
	_load_watched_history, _get_watched_position, _is_fully_watched, _track_watched,
)
from .classifier import (
	_get_classified_dvr, _strip_accents_lower, _strip_tech_markers,
	_CAT_FILM, _CAT_SERIAL, _MOVIE_SUBCAT_LABELS, _SUBCAT_REGISTRY,
	_SUBTITLE_SERIES_PATTERN, _TITLE_EPISODE_PATTERN,
)


class DvrMixin(object):
	def _dvr_entries(self):
		"""Returns the DVR recordings with the limits from the settings applied
		(archive_days_limit, dvr_limit).

		The limits used to be applied ONLY in archive_channels(). The channel list
		showed e.g. "8 days", but after opening the channel all days of the archive
		were listed, because archive_dates()/archive_day()/categories took unfiltered
		entries. All archive views now get the same entries.
		"""
		entries = _get_dvr_finished_cached(self.tvh) or []
		try:
			days_limit = int(self.get_setting('archive_days_limit') or 0)
			if days_limit > 0:
				cutoff = time.time() - days_limit * 86400
				entries = [e for e in entries if _ts(e) >= cutoff]
		except Exception:
			pass
		try:
			dvr_limit = int(self.get_setting('dvr_limit') or 0)
			if dvr_limit > 0:
				# trim only after sorting from the newest, otherwise "max items"
				# depended on the order in which the server returned them.
				entries = sorted(entries, key=_ts, reverse=True)[:dvr_limit]
		except Exception:
			pass
		return entries

	def _dvr_info_labels(self, label_title, entry):
		info = {'title': label_title}
		if not isinstance(entry, dict):
			return info

		def _pick(v):
			if not v:
				return ''
			if isinstance(v, dict):
				for k in ('slk', 'slo', 'cze', 'ces', 'eng'):
					if k in v and v[k]:
						return str(v[k]).strip()
				for _val in v.values():
					if _val:
						return str(_val).strip()
				return ''
			return str(v).strip()

		main = _pick(entry.get('disp_title') or entry.get('title'))
		sub  = _pick(entry.get('disp_subtitle') or entry.get('disp_summary') or entry.get('subtitle') or entry.get('summary'))
		desc = _pick(entry.get('disp_description') or entry.get('description'))

		plot_parts = [p for p in (main, sub, desc) if p]
		if plot_parts:
			info['plot'] = "\n".join(plot_parts)

		try:
			dur = entry.get('duration')
			if dur:
				info['duration'] = int(dur)
			else:
				start = int(entry.get('start_real') or entry.get('start') or 0)
				stop  = int(entry.get('stop_real')  or entry.get('stop')  or 0)
				if start and stop and stop > start:
					info['duration'] = stop - start
		except Exception:
			pass

		return info


	def archive_channels(self):
		if not self._check_tvh_silent():
			# distinguish the states + retry on a transient failure
			_, reason, err = self.get_tvh_state()
			if reason == 'unreachable':
				self.add_dir(
					self._("⟳ TVH unreachable — tap to retry"),
					cmd=self.action_retry_tvh_root,
					info_labels={'title': self._("Retry TVH")})
				# show the underlying error too
				self._render_tvh_error_lines(err)
			else:
				self.add_dir(
					self._("✗ Tvheadend server not configured. Open Settings to fill in host, username, password."),
					cmd=self.settings_menu,
					info_labels={'title': self._("TVH not configured")})
			return

		try:
			# only the channel name and start of every recording - the archive itself
			# is loaded per channel and day, never as a whole
			entries  = _get_dvr_index_cached(self.tvh)
			channels = self.tvh.get_channels()
		except Exception:
			# retry instead of a silent empty list
			if self._add_connlimit_notice():
				return
			try:
				self._invalidate_tvh_login_cache()
			except Exception:
				pass
			self.add_dir(self._("⟳ Failed to load archive — tap to retry"),
			             cmd=self.action_retry_tvh_root,
			             info_labels={'title': self._("Retry")})
			return

		ch_info = {}
		for ch in channels:
			# recordings are matched to channels by name: the channel id differs between
			# the HTTP and HTSP mode, the name is the same in both
			cid = ch.get('name') or ''
			if not cid:
				continue
			ch_info[cid] = {
				'name':   ch.get('name') or cid,
				'number': int(ch.get('number') or 0),
				'icon':   self.tvh.make_icon_url(ch.get('icon_public_url') or None)
			}

		counts = {}
		days   = {}
		for e in entries:
			cid = e.get('channelname') or ''
			if not cid:
				continue
			counts[cid] = counts.get(cid, 0) + 1
			ts = _ts(e)
			if ts > 0:
				days.setdefault(cid, set()).add(_date_key_from_ts(ts))

		items = []
		for cid, cnt in counts.items():
			info    = ch_info.get(cid) or {}
			name    = info.get('name') or cid
			num     = info.get('number', 0)
			icon    = info.get('icon')
			day_cnt = len(days.get(cid) or set())
			items.append((num, _norm_name(name), cid, name, icon, cnt, day_cnt))

		items.sort(key=lambda x: (x[0] if x[0] > 0 else 999999, x[1]))

		for num, _, cid, name, icon, cnt, day_cnt in items:
			# show only the channel name without the number in brackets.
			# The list order still follows `num` (sort key above), only the label
			# isn't formatted with "(num)". The day count stays.
			label = name
			if day_cnt > 0:
				label = '%s - %d %s' % (label, day_cnt, self._('days'))
			self.add_dir(
				label, img=icon, info_labels={'title': label},
				cmd=self.archive_dates, channel_id=cid, channel_name=name
			)


	def recently_watched(self):
		"""Renders the list of recently watched DVR recordings.

		Loads `_load_watched_history()` (JSON in the data dir, persistent across an
		E2 reboot) and looks up the current DVR entry in the cache for every UUID.
		When the entry no longer exists (the user deleted it in TVH), it is skipped.
		Sorted by the last opening (ts desc).
		"""
		if not self._check_tvh_silent():
			_, reason, err = self.get_tvh_state()
			if reason == 'unreachable':
				self.add_dir(
					self._("⟳ TVH unreachable — tap to retry"),
					cmd=self.action_retry_tvh_root,
					info_labels={'title': self._("Retry TVH")})
				hint = self._guess_tvh_error_hint(err)
				if hint:
					self.add_dir(hint,
					             cmd=self.settings_menu,
					             info_labels={'title': self._("Open settings")})
			return

		history = _load_watched_history(self.pstate)
		if not history:
			self.add_dir(
				self._("History is empty — start watching something."),
				info_labels={'title': self._("Recently watched")})
			return

		try:
			# only the watched recordings, loaded by their ids
			entries = self.tvh.get_dvr_by_uuids(list(history.keys()))
		except Exception:
			self.add_dir(
				self._("⟳ Failed to load archive — tap to retry"),
				cmd=self.action_retry_tvh_root,
				info_labels={'title': self._("Retry")})
			return

		# index of the current entries by UUID for a fast lookup
		by_uuid = {}
		for e in entries:
			uuid = e.get('uuid')
			if uuid:
				by_uuid[uuid] = e

		# sort the history by the last opening (ts desc)
		sorted_history = sorted(history.items(),
		                        key=lambda kv: kv[1].get('ts', 0),
		                        reverse=True)

		shown = 0
		for _uuid, _hist_entry in sorted_history:
			fresh_entry = by_uuid.get(_uuid)
			if fresh_entry is None:
				# the entry was deleted from the TVH archive - skip it.
				# It could also be removed from the history JSON, but the stored
				# data is small and the entry may come back later.
				continue
			# render in the same format as the other DVR menus (show_resume=True
			# adds the " (> MM:SS)" suffix when the entry has a recorded resume
			# position).
			self._add_dvr_entry_item(fresh_entry, episode_format=False,
			                          show_resume=True)
			shown += 1

		if shown == 0:
			# all entries of the history were deleted from TVH meanwhile
			self.add_dir(
				self._("Watched entries no longer exist in DVR archive."),
				info_labels={'title': self._("Recently watched")})


	def search(self, keyword=None, search_id=''):
		"""Search in the DVR archive by title (diacritics-insensitive).

		The ArchivCZSK framework calls this method after the user clicked the item
		added via `add_search_dir()` and entered text in the keyboard popup. The
		signature `(keyword, search_id)` must match exactly - otherwise the framework
		raises TypeError.

		The match is case-insensitive and diacritics-insensitive - text typed without
		accents finds titles with them. The helper _strip_accents_lower (module level)
		normalises the text via NFD + Mn filter, the same mechanism as in the
		classification of DVR entries.

		Match scope: 'disp_title' + 'disp_subtitle'. The description isn't matched,
		so the user doesn't get a flood of false-positive results.

		Deduplication by the key (title, subtitle[:80]) - 7x24 autorec duplicates are
		grouped into one result.

		Limit: 200 results (the UI would become unusable with thousands of items).
		On overflow an info about the limit is shown.
		"""
		if not self._check_tvh_silent():
			_, reason, err = self.get_tvh_state()
			if reason == 'unreachable':
				self.add_dir(
					self._("⟳ TVH unreachable — tap to retry"),
					cmd=self.action_retry_tvh_root,
					info_labels={'title': self._("Retry TVH")})
				hint = self._guess_tvh_error_hint(err)
				if hint:
					self.add_dir(hint,
					             cmd=self.settings_menu,
					             info_labels={'title': self._("Open settings")})
			else:
				self.add_dir(
					self._("✗ Tvheadend server not configured."),
					cmd=self.settings_menu,
					info_labels={'title': self._("TVH not configured")})
			return

		# the keyboard popup returns a byte string on py2 - the search below works
		# with text (unicodedata.normalize() raises TypeError for a byte string)
		if isinstance(keyword, bytes):
			keyword = keyword.decode('utf-8', 'replace')

		if not keyword or len(keyword.strip()) < 2:
			self.add_dir(
				self._("Please type at least 2 characters."),
				info_labels={'title': self._("Search")})
			return

		query = _strip_accents_lower(keyword.strip())

		try:
			# the server filters the archive (title and subtitle), the receiver gets only the matches
			entries = self.tvh.search_dvr(keyword.strip())
		except Exception:
			try:
				self._invalidate_tvh_login_cache()
			except Exception:
				pass
			self.add_dir(
				self._("⟳ Failed to load archive — tap to retry"),
				cmd=self.action_retry_tvh_root,
				info_labels={'title': self._("Retry")})
			return

		# match + dedup + collect timestamps for sorting by recency
		seen = set()
		matches = []
		for e in entries:
			title = e.get('disp_title') or ''
			subtitle = e.get('disp_subtitle') or ''
			if not title and not subtitle:
				continue
			norm_t = _strip_accents_lower(title)
			norm_s = _strip_accents_lower(subtitle)
			if query not in norm_t and query not in norm_s:
				continue
			# dedup key (the same as the _get_classified_dvr 7x24 dedup)
			key = (norm_t, norm_s[:80])
			if key in seen:
				continue
			seen.add(key)
			matches.append(e)

		if not matches:
			self.add_dir(
				self._("✗ Nothing found for: %s") % keyword,
				info_labels={
					'title': self._("Search"),
					'plot': self._("Try a shorter or simpler query. "
					               "Diacritics are ignored.")
				})
			return

		# sort by the newest records.
		# The key used to be `e.get('start_real')`, which exists only in HTTP API
		# entries. In HTSP mode the entries have only 'start', so the key was 0 for
		# all and the search results weren't sorted at all. _ts() handles both
		# forms.
		matches.sort(key=_ts, reverse=True)

		# limit + info on overflow
		LIMIT = 200
		total = len(matches)
		if total > LIMIT:
			self.add_dir(
				self._("Found %d results — showing first %d (most recent). "
				       "Refine the search for fewer results.") % (total, LIMIT),
				info_labels={'title': self._("Search")})
			matches = matches[:LIMIT]
		else:
			self.add_dir(
				self._("Found %d result(s) for: %s") % (total, keyword),
				info_labels={'title': self._("Search")})

		# render the results - the same format as the other DVR menus (date · sub · channel)
		for e in matches:
			self._add_dvr_entry_item(e, episode_format=False)


	def archive_dates(self, channel_id, channel_name=None):
		# instead of a silent empty list on a TVH transient failure show a retry
		# item (parallel to archive_channels). Otherwise the user clicks a channel
		# in the archive while TVH is unavailable and only ".." (parent) is shown -
		# it looked like an empty archive.
		if not self._check_tvh_silent():
			_, reason, err = self.get_tvh_state()
			if reason == 'unreachable':
				self.add_dir(self._("⟳ TVH unreachable — tap to retry"),
				             cmd=self.action_retry_tvh_root,
				             info_labels={'title': self._("Retry TVH")})
				self._render_tvh_error_lines(err)
			return

		try:
			entries = _get_dvr_index_cached(self.tvh)
		except Exception:
			# retry instead of a silent empty list here too
			if self._add_connlimit_notice():
				return
			try:
				self._invalidate_tvh_login_cache()
			except Exception:
				pass
			self.add_dir(self._("⟳ Failed to load archive — tap to retry"),
			             cmd=self.action_retry_tvh_root,
			             info_labels={'title': self._("Retry")})
			return

		channel_name = channel_name or channel_id
		entries = [e for e in entries if (e.get('channelname') or '') == channel_name]

		by_date = {}
		for e in entries:
			ts = _ts(e)
			if ts <= 0:
				continue
			d = _date_key_from_ts(ts)
			by_date.setdefault(d, []).append(e)

		for d in sorted(by_date.keys(), reverse=True):
			cnt   = len(by_date[d])
			label = '%s (%d)' % (d, cnt)
			self.add_dir(label, info_labels={'title': label}, cmd=self.archive_day, channel_id=channel_id, date=d, channel_name=channel_name)


	def archive_day(self, channel_id, date, channel_name=None):
		if not self._check_tvh_silent():
			return

		try:
			# the recordings of this channel and day only, filtered by the server (an hour
			# of margin on both sides: the day is decided below by the real start)
			day0 = int(time.mktime(datetime.strptime(date, '%Y-%m-%d').timetuple()))
			entries = self.tvh.get_dvr_channel_day(channel_name or channel_id, day0 - 3600, day0 + 90000 + 3600)
		except Exception:
			self.add_dir(self._("⟳ Failed to load archive — tap to retry"),
			             cmd=self.action_retry_tvh_root,
			             info_labels={'title': self._("Retry")})
			return
		day = [e for e in entries if _ts(e) > 0 and _date_key_from_ts(_ts(e)) == date]
		day.sort(key=_ts, reverse=True)

		for e in day:
			title = e.get('disp_title') or e.get('title') or self._("Recording")
			ts    = _ts(e)
			tstr  = datetime.fromtimestamp(ts).strftime('%H:%M') if ts > 0 else ''
			label = '%s %s' % (tstr, title) if tstr else title
			label = self._append_watch_markers(label, e.get('uuid'), show_resume=True)
			icon  = self.tvh.make_icon_url(e.get('channel_icon') or None)
			self.add_video(
				label, img=icon, info_labels=self._dvr_info_labels(label, e),
				cmd=self.play_dvr, entry=e, download=False
			)

	# ------------------------------------------------------------------
	# Top-level DVR categorisation
	# ------------------------------------------------------------------

	def archive_by_category(self, cat_id, page=0):
		"""Top-level opening of a category.

		- for Movies and Series it shows the subgenres first (Drama/Sci-fi/Comedy/...)
		- for the other categories directly a flat list of recordings
		- for Series in "Other" the original behaviour (list of series) is kept
		"""
		if not self._check_tvh_silent():
			# distinguish the states + retry on a transient failure
			_, reason, err = self.get_tvh_state()
			if reason == 'unreachable':
				self.add_dir(
					self._("⟳ TVH unreachable — tap to retry"),
					cmd=self.action_retry_tvh_root,
					info_labels={'title': self._("Retry TVH")})
				self._render_tvh_error_lines(err)
			else:
				self.add_dir(
					self._("✗ Tvheadend server not configured."),
					cmd=self.settings_menu,
					info_labels={'title': self._("TVH not configured")})
			return

		try:
			by_top, by_subcat, _counts, series_by_canonical, series_subcat_titles \
				= _get_classified_dvr(self._dvr_entries(), self.pstate.dvr_classify_cache)
		except Exception:
			if self._add_connlimit_notice():
				return
			try:
				self._invalidate_tvh_login_cache()
			except Exception:
				pass
			self.add_dir(self._("⟳ Failed to load archive — tap to retry"),
			             cmd=self.action_retry_tvh_root,
			             info_labels={'title': self._("Retry")})
			return

		# Movies -> show the subgenres
		if cat_id == _CAT_FILM:
			for sub_id, sub_label in _MOVIE_SUBCAT_LABELS:
				entries = by_subcat.get((_CAT_FILM, sub_id), [])
				if not entries:
					continue
				self.add_dir(self._(sub_label),
				             info_labels={'title': self._(sub_label)},
				             cmd=self.archive_movie_subgenre,
				             sub_id=sub_id)
			return

		# Series -> show the series subgenres
		if cat_id == _CAT_SERIAL:
			for sub_id, sub_label in _MOVIE_SUBCAT_LABELS:
				titles = series_subcat_titles.get((_CAT_SERIAL, sub_id))
				if not titles:
					continue
				self.add_dir(self._(sub_label),
				             info_labels={'title': self._(sub_label)},
				             cmd=self.archive_series_subgenre,
				             sub_id=sub_id)
			return

		# other categories with subgenres via the registry
		# (Sport, News, Shows, Kids, Music, Arts, Documentaries, Hobby)
		cfg = _SUBCAT_REGISTRY.get(cat_id)
		if cfg and cfg[1] is not None:
			labels = cfg[0]
			for sub_id, sub_label in labels:
				entries = by_subcat.get((cat_id, sub_id), [])
				if not entries:
					continue
				self.add_dir(self._(sub_label),
				             info_labels={'title': self._(sub_label)},
				             cmd=self.archive_generic_subgenre,
				             top_cat=cat_id, sub_id=sub_id)
			return

		# categories without subgenres (e.g. Uncategorised) - flat list
		self._add_dvr_page(by_top.get(cat_id) or [], page, self.archive_by_category, cat_id=cat_id)


	def archive_movie_subgenre(self, sub_id, page=0):
		"""Flat list of movies in a subgenre (e.g. Movies -> Action)."""
		if not self._check_tvh_silent():
			return

		try:
			_by_top, by_subcat, _, _, _ = _get_classified_dvr(self._dvr_entries(), self.pstate.dvr_classify_cache)
		except Exception:
			self.add_dir(self._("⟳ Failed to load — tap to retry"),
			             cmd=self.action_retry_tvh_root,
			             info_labels={'title': self._("Retry")})
			return

		self._add_dvr_page(by_subcat.get((_CAT_FILM, sub_id)) or [], page, self.archive_movie_subgenre, sub_id=sub_id)


	def archive_generic_subgenre(self, top_cat, sub_id, page=0):
		"""Generic method showing the recordings in a subgenre of any top category
		(News, Shows, Kids, Music, Arts, Documentaries, Hobby, and Sport).

		Movies and Series keep separate methods (archive_movie_subgenre,
		archive_series_subgenre), because Series show a list of titles, not a list
		of episodes.
		"""
		if not self._check_tvh_silent():
			return

		try:
			_by_top, by_subcat, _, _, _ = _get_classified_dvr(self._dvr_entries(), self.pstate.dvr_classify_cache)
		except Exception:
			self.add_dir(self._("⟳ Failed to load — tap to retry"),
			             cmd=self.action_retry_tvh_root,
			             info_labels={'title': self._("Retry")})
			return

		self._add_dvr_page(by_subcat.get((top_cat, sub_id)) or [], page, self.archive_generic_subgenre, top_cat=top_cat, sub_id=sub_id)


	def archive_series_subgenre(self, sub_id):
		"""List of series within a subgenre (e.g. Series -> Crime).

		A click on a series opens the list of its episodes.
		"""
		if not self._check_tvh_silent():
			return

		try:
			_, _, _, series_by_canonical, series_subcat_titles \
				= _get_classified_dvr(self._dvr_entries(), self.pstate.dvr_classify_cache)
		except Exception:
			self.add_dir(self._("⟳ Failed to load — tap to retry"),
			             cmd=self.action_retry_tvh_root,
			             info_labels={'title': self._("Retry")})
			return

		titles = series_subcat_titles.get((_CAT_SERIAL, sub_id)) or set()
		# sort: newest episode desc
		sorted_titles = sorted(
			titles,
			key=lambda t: _ts(series_by_canonical[t][0])
			              if series_by_canonical.get(t) else 0,
			reverse=True
		)
		for title in sorted_titles:
			eps = series_by_canonical.get(title) or []
			# icon from the newest episode
			icon = None
			if eps:
				try:
					icon = self.tvh.make_icon_url(
						eps[0].get('channel_icon') or None)
				except Exception:
					pass
			# without the episode count in brackets
			self.add_dir(title, img=icon,
			             info_labels={'title': title},
			             cmd=self.archive_series,
			             series_title=title)


	def archive_series(self, series_title):
		"""Shows the episodes of a specific series, newest first.

		series_title is the canonical title (without the "(N)" suffix).
		"""
		if not self._check_tvh_silent():
			return

		try:
			_, _, _, series_by_canonical, _ = _get_classified_dvr(self._dvr_entries(), self.pstate.dvr_classify_cache)
		except Exception:
			self.add_dir(self._("⟳ Failed to load — tap to retry"),
			             cmd=self.action_retry_tvh_root,
			             info_labels={'title': self._("Retry")})
			return

		eps = series_by_canonical.get(series_title) or []
		if not eps:
			self.add_dir(self._("(no episodes found)"),
			             cmd=self.root,
			             info_labels={'title': series_title})
			return

		for e in eps:
			self._add_dvr_entry_item(e, episode_format=True)


	def _append_watch_markers(self, label, uuid, show_resume=True):
		"""Appends markers to the end of the label: ' *' when the recording was watched
		(>=80 %) and/or ' (> M:SS)' resume position (when >=30 s). Used by all DVR
		listings. Diacritics-safe ASCII, without Unicode glyph dependencies.
		"""
		try:
			if _is_fully_watched(uuid, self.pstate):
				label = label + ' *'
		except Exception:
			pass
		if show_resume:
			try:
				pos, _dur = _get_watched_position(uuid, self.pstate)
				if pos and pos >= 30:  # below 30 s there is no point showing it
					mins = int(pos) // 60
					secs = int(pos) % 60
					if mins >= 60:
						hrs = mins // 60
						mins = mins % 60
						label = label + ' (▶ %d:%02d:%02d)' % (hrs, mins, secs)
					else:
						label = label + ' (▶ %d:%02d)' % (mins, secs)
			except Exception:
				pass
		return label

	DVR_PAGE_SIZE = 100

	def _add_dvr_page(self, entries, page, cmd, **cmd_args):
		"""One page of a list of recordings and the item for the next page - a genre can
		hold thousands of recordings and the receiver can't show them in one list."""
		try:
			page = max(0, int(page or 0))
		except Exception:
			page = 0
		start = page * self.DVR_PAGE_SIZE
		for e in entries[start:start + self.DVR_PAGE_SIZE]:
			self._add_dvr_entry_item(e)
		if len(entries) > start + self.DVR_PAGE_SIZE:
			pages = (len(entries) + self.DVR_PAGE_SIZE - 1) // self.DVR_PAGE_SIZE
			self.add_next(cmd=cmd, page_info=(page + 2, pages), page=page + 1, **cmd_args)

	def _add_dvr_entry_item(self, e, episode_format=False, show_resume=True):
		"""Helper - adds one DVR recording item to the menu.

		Common code for archive_by_category, archive_movie_subgenre,
		archive_series. episode_format=True gives another label form
		(prefer X/Y vs full title).

		show_resume=True adds the "> MM:SS" suffix after the label when the entry
		has a recorded resume position. Default False - used only in
		recently_watched() so the user knows where to continue.
		"""
		title = e.get('disp_title') or e.get('title') or self._("Recording")
		sub = (e.get('disp_subtitle') or '').strip()
		ts = _ts(e)
		dstr = datetime.fromtimestamp(ts).strftime('%d.%m. %H:%M') if ts > 0 else ''
		ch = e.get('channelname') or ''

		if episode_format:
			# inside a specific series: the series name is in the header and the
			# episode description in the info panel on the right, so the row only needs
			# the episode identifier (season/part) + date + channel (to show where it
			# comes from) - without the long episode name, which got cut off anyway.
			m = _SUBTITLE_SERIES_PATTERN.match(sub)
			if m:
				ep_id = sub[:m.end()].strip()
			else:
				clean_title = _strip_tech_markers(title)
				m2 = _TITLE_EPISODE_PATTERN.search(clean_title)
				ep_id = ''
				if m2:
					cand = m2.group(1)
					try:
						if not (1900 <= int(cand) <= 2099):  # not a year
							ep_id = '(%s)' % cand
					except ValueError:
						ep_id = '(%s)' % cand
			parts = [p for p in (ep_id, dstr, ch) if p]
			label = ' · '.join(parts) if parts else title
		else:
			# outside (Movies, Documentaries, etc.) - "date · title · channel"
			parts = [p for p in (dstr, title, ch) if p]
			label = ' · '.join(parts)

		# markers (watched star + resume position) at the end of the label.
		label = self._append_watch_markers(label, e.get('uuid'), show_resume=show_resume)
		icon = self.tvh.make_icon_url(e.get('channel_icon') or None)
		self.add_video(
			label, img=icon,
			info_labels=self._dvr_info_labels(label, e),
			cmd=self.play_dvr, entry=e, download=False
		)


	def get_url_by_dvr_key(self, entry_url):
		"""Real address of a recording for the local endpoint (see _local_play_url)."""
		if not entry_url.startswith('dvrfile/') or '..' in entry_url:
			return None
		return self.tvh.make_dvr_ticket_url(entry_url)

	def play_dvr(self, entry):
		if not self._check_tvh_silent():
			return

		# track the opening in the watched history (root menu shortcut)
		try:
			_track_watched(entry, self.pstate)
		except Exception:
			pass

		url   = self._local_play_url('playdvr', entry['url']) if entry.get('url') else None
		title = entry.get('disp_title') or entry.get('channelname') or self._("DVR")

		# resume playback from the last position. When the entry has a recorded
		# position from a previous stop event and the user has the
		# 'save_last_play_pos' toggle enabled (default ON), resume_time_sec is
		# sent to the framework streamer - ArchivCZSK takes it from the settings
		# and the streamer starts from that second.
		#
		# Don't resume when position == 0 (entry finished / auto-cleared above
		# 95 %) or when the position is below 30s (too close to the start, no
		# point resuming a few seconds).
		settings = self._player_settings() or {}
		# recordings always use the framework player ("Use player") - the native DVB
		# player can't seek in an HTTP file
		try:
			save_resume = self.get_setting('save_last_play_pos')
			save_resume = bool(save_resume) if isinstance(save_resume, bool) \
				else str(save_resume).strip().lower() in ('true', '1', 'yes')
		except Exception:
			save_resume = True  # default ON

		if save_resume:
			try:
				pos, _dur = _get_watched_position(entry.get('uuid'), self.pstate)
				if pos and pos >= 30:
					settings['resume_time_sec'] = int(pos)
			except Exception:
				pass

		# send data_item=entry so that the stats() callback (called by the
		# framework on the end/next playback event) can correlate the position
		# with the specific DVR entry.
		# HTSP and HTTP mode: the DVR goes directly via TVH HTTP (dvrfile/<idStr>),
		# it is a finished file -> download=True (the same behaviour).
		self.add_play(
			title, url,
			info_labels={'title': title},
			data_item=entry,
			settings=settings,
			live=False,
			download=True,
		)
