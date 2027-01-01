# -*- coding: utf-8 -*-
import threading
from collections import OrderedDict
from uuid import uuid4

# #################################################################################################
# The played address is written to the log by ArchivCZSK and the log is sent with bug reports.
# A stream key encoded directly in the address can be read from it (base64), so the address
# carries only a random key and the data stay in memory.
# #################################################################################################


class StreamKeys(object):
	MAX_KEYS = 200

	def __init__(self):
		self.keys = OrderedDict()
		self.lock = threading.Lock()

	def put(self, data):
		key = uuid4().hex
		with self.lock:
			self.keys[key] = data
			while len(self.keys) > self.MAX_KEYS:
				self.keys.popitem(last=False)
		return key

	def get(self, key):
		with self.lock:
			data = self.keys.pop(key, None)
			if data is not None:
				# the one in use is dropped as the last (the player asks for it repeatedly)
				self.keys[key] = data
		return data
