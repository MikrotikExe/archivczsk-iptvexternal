# -*- coding: utf-8 -*-
import os
import re


class BouquetRadioMixin(object):
	"""Radio bouquet management for TvheadendBouquetXmlEpgGenerator:
	ensuring/cleaning the radio bouquets, fixing file names, moving from TV.
	Depends on _read_lines/_write_lines/get_setting/_log (BouquetCommonMixin, via MRO)."""

	def _ensure_bouquets_radio_has(self, bouquet_filename):
		base = "/etc/enigma2"
		br = os.path.join(base, "bouquets.radio")

		line_need = '#SERVICE 1:7:2:0:0:0:0:0:0:0:FROM BOUQUET "%s" ORDER BY bouquet' % bouquet_filename

		lines = self._read_lines(br)
		if not lines:
			lines = [
				'#NAME Bouquets (Radio)',
				line_need,
			]
			if self._write_lines(br, lines):
				self._log("Created bouquets.radio + added %s" % bouquet_filename)
			return

		for ln in lines:
			if bouquet_filename in ln and "FROM BOUQUET" in ln:
				return

		out = []
		inserted = False
		for ln in lines:
			out.append(ln)
			if (not inserted) and ln.startswith("#NAME"):
				out.append(line_need)
				inserted = True
		if not inserted:
			out.append(line_need)

		if self._write_lines(br, out):
			self._log("Patched bouquets.radio: added %s" % bouquet_filename)

	def _remove_from_bouquets_tv(self, bouquet_filenames):
		base = "/etc/enigma2"
		bt = os.path.join(base, "bouquets.tv")

		lines = self._read_lines(bt)
		if not lines:
			return

		def _hit(line):
			for b in bouquet_filenames:
				if ('FROM BOUQUET "%s"' % b) in line:
					return True
			return False

		new_lines = [ln for ln in lines if not _hit(ln)]
		if new_lines != lines:
			if self._write_lines(bt, new_lines):
				self._log("Removed radio bouquet(s) from bouquets.tv: %s" % (", ".join(bouquet_filenames)))

	def _fix_radio_bouquet_filenames(self):
		# entry/exit logging and count tracking for diagnostics. Without it the
		# function ran silently and when it failed (e.g. a rename race, IOError or
		# a permission issue on /etc/enigma2) the exception was caught higher in
		# `_post()` via `try/except: pass`, which left userbouquet.tvheadend_radio.tv
		# in bouquets.tv instead of being moved to bouquets.radio.
		if not self.get_setting("enable_userbouquet_radio"):
			self._log("_fix_radio_bouquet_filenames: skipped (enable_userbouquet_radio=False)")
			return

		self._log("_fix_radio_bouquet_filenames: started")

		base = "/etc/enigma2"
		try:
			files = os.listdir(base)
		except Exception as e:
			self._log("_fix_radio_bouquet_filenames: listdir(%s) failed: %s" % (base, e))
			return

		remove_from_tv = []

		renamed_to = []
		for fn in files:
			lfn = fn.lower()
			if not fn.startswith("userbouquet."):
				continue
			if not fn.endswith(".tv"):
				continue
			# only the radio bouquet of this configuration profile - never files of
			# other profiles or of other addons
			if not self._is_own_radio_bouquet(fn):
				continue

			src = os.path.join(base, fn)

			dst_fn = fn[:-3] + ".radio"
			dst = os.path.join(base, dst_fn)

			remove_from_tv.append(fn)

			try:
				if os.path.isfile(dst):
					try:
						os.remove(src)
					except Exception as e:
						self._log("Radio bouquet: cannot remove duplicate %s: %s" % (src, e))
					renamed_to.append(dst_fn)
					continue

				os.rename(src, dst)
				renamed_to.append(dst_fn)
				self._log("Radio bouquet rename: %s -> %s" % (fn, dst_fn))
			except Exception as e:
				self._log("Radio bouquet rename FAILED: %s -> %s: %s" % (fn, dst_fn, e))
				continue

		br = os.path.join(base, "bouquets.radio")
		lines = self._read_lines(br)
		if lines:
			new_lines = []
			changed = False
			for line in lines:
				m = re.search(r'FROM BOUQUET \"(userbouquet\.[^\"]+)\.tv\"', line)
				if m and self._is_own_radio_bouquet(m.group(1) + ".tv"):
					base_name = m.group(1)
					new_line = line.replace(base_name + ".tv", base_name + ".radio")
					if new_line != line:
						changed = True
						line = new_line
				new_lines.append(line)
			if changed and self._write_lines(br, new_lines):
				self._log("Patched bouquets.radio references (.tv -> .radio)")

		for fn in list(remove_from_tv):
			remove_from_tv.append(fn[:-3] + ".radio")
		self._remove_from_bouquets_tv(sorted(set(remove_from_tv)))

		target = self._bouquet_file_name('radio', 'radio')
		if os.path.isfile(os.path.join(base, target)):
			self._ensure_bouquets_radio_has(target)
			self._log("_fix_radio_bouquet_filenames: done (target %s already exists, renamed=%d)"
			          % (target, len(renamed_to)))
			return

		try:
			for fn in os.listdir(base):
				lfn = fn.lower()
				if not fn.startswith("userbouquet.") or not fn.endswith(".radio"):
					continue
				if self._is_own_radio_bouquet(fn):
					self._ensure_bouquets_radio_has(fn)
					self._log("_fix_radio_bouquet_filenames: done (renamed=%d, found existing radio bouquet=%s)"
					          % (len(renamed_to), fn))
					return
		except Exception as e:
			self._log("_fix_radio_bouquet_filenames: scan for existing .radio failed: %s" % e)

		if renamed_to:
			self._ensure_bouquets_radio_has(renamed_to[0])

		self._log("_fix_radio_bouquet_filenames: done (renamed=%d files, remove_from_tv=%d)"
		          % (len(renamed_to), len(remove_from_tv)))

	def _cleanup_orphaned_radio_bouquets(self):
		# when enable_userbouquet is switched off the framework deletes only the
		# `userbouquet.<prefix>.tv` files (by `userbouquet_file_name`). The Tvheadend
		# radio userbouquet has the `.radio` extension (after the
		# _fix_radio_bouquet_filenames rename), so the framework doesn't catch it.
		# This method finishes the job: deletes the orphaned .radio file of this
		# configuration profile and removes its reference from bouquets.radio.
		base = "/etc/enigma2"
		try:
			files = os.listdir(base)
		except Exception as e:
			self._log("_cleanup_orphaned_radio_bouquets: listdir failed: %s" % e)
			return

		removed_files = []
		for fn in files:
			lfn = fn.lower()
			if not fn.startswith("userbouquet."):
				continue
			if not fn.endswith(".radio"):
				continue
			# safety check: delete only the radio bouquet of this configuration profile,
			# not e.g. m3u_iptv.radio (from e2m3u2bouquet), favourites.radio or the
			# bouquet of another profile.
			if not self._is_own_radio_bouquet(fn):
				continue

			path = os.path.join(base, fn)
			try:
				os.remove(path)
				removed_files.append(fn)
				self._log("_cleanup_orphaned_radio_bouquets: removed %s" % fn)
			except Exception as e:
				self._log("_cleanup_orphaned_radio_bouquets: cannot remove %s: %s" % (fn, e))

		# remove the references from bouquets.radio
		if removed_files:
			br = os.path.join(base, "bouquets.radio")
			lines = self._read_lines(br)
			if lines:
				def _hit(line):
					for f in removed_files:
						if ('FROM BOUQUET "%s"' % f) in line:
							return True
					return False
				new_lines = [ln for ln in lines if not _hit(ln)]
				if new_lines != lines:
					if self._write_lines(br, new_lines):
						self._log("_cleanup_orphaned_radio_bouquets: patched bouquets.radio (removed %d refs)"
						          % (len(lines) - len(new_lines)))

		self._log("_cleanup_orphaned_radio_bouquets: done (removed %d files)" % len(removed_files))
