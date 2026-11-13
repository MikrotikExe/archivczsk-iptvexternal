# -*- coding: utf-8 -*-
"""
DVR archive classifier.

Classifies TVH DVR recordings into categories (Movies / Series / News /
Show / Sport / Children / Music / Arts / Documentaries / Hobby / Other)
and sub-categories (Action / Crime / Drama / Sci-fi / etc.) using:

1. Channel-based hints (children channel = children, Sport = sport, ...)
2. DVB-SI Level 1 content_type → category mapping
3. Title corpus lookup (~1945 hand-curated titles from JSON)
4. Keyword regex fallback in title/subtitle/description
5. IMDb GraphQL lookup (optional) - opt-in via settings

Public API (called from provider.py):
  - _classify_dvr_entry(entry) → (top_cat_id, sub_cat_id_or_None)
  - _determine_top_cat(entry) → top_cat_id
  - _movie_subgenre(entry) → mv_* sub-cat ID
  - _classify_all(entries) → (entries_by_top, entries_by_subcat, counts,
                              series_by_canonical, series_subcat_titles)
  - _CAT_LABELS_ORDER, _MV_LABELS_ORDER - display labels
  - Constants: _CAT_FILM, _CAT_SERIAL, ..., _MV_AKCNY, _MV_DRAMA, ...

Compatibility: Python 2.7 + Python 3.x. No f-strings, walrus, type hints.
"""

from __future__ import absolute_import, unicode_literals, print_function

import os
import io
import json
import time

# N_() gettext no-op marker for translation extraction.
# The category label strings (Movies, Series, ...) are defined HERE in
# classifier.py, but the translation is applied in provider.py via self._().
# Without this marker xgettext (rebuild_lang.sh) wouldn't find them as
# translatable and would mark them obsolete (#~) in the .po files.
# N_() returns the string unchanged (no runtime effect), but xgettext
# recognizes it as a translatable string. rebuild_lang.sh must be run with
# keyword N_ (see the note at _CAT_LABELS_ORDER).
def N_(s):
	return s

# Callback-based logging via the framework cp.log_info(). The provider
# sets the callback in __init__. Without a callback (test mode)
# the log entries are silenced.
_LOG_CALLBACK = None

def set_log_callback(callback):
	"""Sets the log callback. Called once on provider init."""
	global _LOG_CALLBACK
	_LOG_CALLBACK = callback if callable(callback) else None

def _log(msg):
	"""Logs an info-level message via the framework callback (goes to archivCZSK.log).
	Silent when no callback is set."""
	try:
		if _LOG_CALLBACK is not None:
			_LOG_CALLBACK('[Tvheadend.classifier] ' + str(msg))
	except Exception:
		pass

# Lazy IMDb lookup - imported on demand in _classify_dvr_entry() so the import
# doesn't run when the classifier is loaded (the module is opt-in via the online_metadata_lookup setting).

import re as _re_dvr  # alias so _re isn't carried to other places
import unicodedata as _unicodedata_dvr


# local copy of the _ts() helper - importing it from provider.py would
# create a cyclic import. _ts is a trivial timestamp extractor for a DVR entry.
def _ts(e):
	try:
		return int(e.get('start_real') or e.get('start') or 0)
	except Exception:
		return 0




# Helper stripping diacritics and lower-casing text before a regex match.
# Slovak/Czech keyword matching would otherwise fail on "spr[a-acute]vy" vs "sprav"
# (different characters even with the IGNORECASE flag). Solution: for matching
# both the text and the keywords are kept without diacritics. The strip
# is O(n), negligible.
def _strip_accents_lower(s):
	"""Returns the text without diacritics and in lowercase. For regex matching."""
	if not s:
		return ''
	# NFD: accented letter -> base letter + combining mark
	nfd = _unicodedata_dvr.normalize('NFD', s)
	# Filter combining marks (category Mn = Mark, nonspacing)
	stripped = ''.join(c for c in nfd if _unicodedata_dvr.category(c) != 'Mn')
	return stripped.lower()


# --------------------------------------------------------------------------
# Regex patterns
# --------------------------------------------------------------------------
# "25/31 ..." in the subtitle (old broadcaster format)
_SUBTITLE_SERIES_PATTERN = _re_dvr.compile(r'^\s*\d+/\d+\b')

# "(N)" or "(N) (XX)" at the end of the title - N is 1-9999 (episode or year)
_TITLE_EPISODE_PATTERN = _re_dvr.compile(
	r'\((\d{1,4})\)\s*(?:\([A-Z]{1,3}\))?\s*$'
)

# Single tech/audio/subtitle marker - extend when another one shows up.
# Note: DTS-HD must be before DTS so the alternation catches the longer variant.
_TECH_MARKER = (
	r'(?:DD5\.1|DTS-HD|DTS-MA|UHD|DTS|5\.1|7\.1|ST|HD|AD|SS|3D|DD|TT|P)'
)
# Parens with 1+ tech markers in one bracket, separated by a comma or
# slash (with or without whitespace), e.g. "(AD,ST)", "(HD, DD5.1)",
# "(AD/ST)", "(AD, ST, HD)". Otherwise the same series with different tech
# flags would end up as separate entries next to the main group.
_TECH_MARKER_PATTERN = _re_dvr.compile(
	r'\s*\(\s*' + _TECH_MARKER +
	r'(?:\s*[,/]\s*' + _TECH_MARKER + r')*\s*\)\s*',
	_re_dvr.IGNORECASE
)


def _strip_tech_markers(text):
	"""Removes '(ST)', '(HD)', '(AD)', '(AD,ST)', '(HD, DD5.1)' etc. from the text."""
	if not text:
		return ''
	return _TECH_MARKER_PATTERN.sub(' ', text).strip()


def _has_episode_suffix(title):
	"""True when the title ends with '(N)' and N is an episode (not a year 1900-2099)."""
	clean = _strip_tech_markers(title)
	m = _TITLE_EPISODE_PATTERN.search(clean)
	if not m:
		return False
	try:
		n = int(m.group(1))
	except (ValueError, TypeError):
		return False
	# Production year of a movie (typically 1900-2099) -> not an episode
	if 1900 <= n <= 2099:
		return False
	# Otherwise (1-1899, 2100+) -> episode
	if 1 <= n <= 9999:
		return True
	return False


def _series_canonical_title(title):
	"""Strips the episode suffix + tech markers - so episodes of the same series
	can be grouped under one name.

	"Otec Brown IV (1)"   → "Otec Brown IV"
	"Otec Brown IV (2)"   → "Otec Brown IV"
	"Cesty domů II (31) (ST)" → "Cesty domů II"
	"Casablanca (1942)"   -> "Casablanca (1942)"  (year, not an episode)
	"""
	if not title:
		return ''
	clean = _strip_tech_markers(title).strip()
	m = _TITLE_EPISODE_PATTERN.search(clean)
	if m:
		try:
			n = int(m.group(1))
			# Strip only when N is NOT a production year
			if not (1900 <= n <= 2099):
				clean = clean[:m.start()].strip()
		except (ValueError, TypeError):
			pass
	return clean


# --------------------------------------------------------------------------
# Top-level categories
# --------------------------------------------------------------------------
_CAT_FILM           = 'film'
_CAT_SERIAL         = 'serial'
_CAT_SPRAVODAJSTVO  = 'spravodajstvo'
_CAT_SHOW           = 'show'
_CAT_SPORT          = 'sport'
_CAT_DETSKE         = 'detske'
_CAT_HUDBA          = 'hudba'
_CAT_UMENIE         = 'umenie'
_CAT_DOKUMENTY      = 'dokumenty'
_CAT_HOBBY          = 'hobby'
_CAT_INE            = 'ine'

# DVB EIT content_type (top nibble) -> our category.
_CT_TO_CAT_BASE = {
	2:  _CAT_SPRAVODAJSTVO,
	3:  _CAT_SHOW,
	4:  _CAT_SPORT,
	5:  _CAT_DETSKE,
	6:  _CAT_HUDBA,
	7:  _CAT_UMENIE,
	8:  _CAT_SHOW,            # Social/Political magazines -> merged with Show
	9:  _CAT_DOKUMENTY,
	10: _CAT_HOBBY,
	# 0, 1, 11 are handled elsewhere:
	#   1  = movie vs series heuristics
	#   0, 11 = keyword fallback
}

# Order and labels.
_CAT_LABELS_ORDER = (
	(_CAT_FILM,           N_('Movies')),
	(_CAT_SERIAL,         N_('Series')),
	(_CAT_SPORT,          N_('Sport')),
	(_CAT_SPRAVODAJSTVO,  N_('News')),
	(_CAT_SHOW,           N_('Shows / Entertainment')),
	(_CAT_DETSKE,         N_('Children')),
	(_CAT_HUDBA,          N_('Music')),
	(_CAT_UMENIE,         N_('Arts / Culture')),
	(_CAT_DOKUMENTY,      N_('Documentaries / Educational')),
	(_CAT_HOBBY,          N_('Leisure / Hobby')),
	(_CAT_INE,            N_('Uncategorized')),
)


# --------------------------------------------------------------------------
# Sub-genres (sub-categories) for Movies and Series
# --------------------------------------------------------------------------
_MV_AKCNY       = 'mv_akcny'
_MV_DRAMA       = 'mv_drama'
_MV_KOMEDIA     = 'mv_komedia'
_MV_KRIMI       = 'mv_krimi'
_MV_SCIFI       = 'mv_scifi'
_MV_ROMANTIKA   = 'mv_romantika'
_MV_HOROR       = 'mv_horor'
_MV_DOBRODR     = 'mv_dobrodruzny'
_MV_ANIMAK      = 'mv_animovany'
_MV_HISTORICKY  = 'mv_historicky'
_MV_WESTERN     = 'mv_western'
_MV_INE         = 'mv_ine'

_MOVIE_SUBCAT_LABELS = (
	(_MV_AKCNY,      N_('Action')),
	(_MV_KOMEDIA,    N_('Comedy')),
	(_MV_KRIMI,      N_('Crime / Thriller / Detective')),
	(_MV_DRAMA,      N_('Drama')),
	(_MV_SCIFI,      N_('Sci-fi / Fantasy')),
	(_MV_ROMANTIKA,  N_('Romance')),
	(_MV_HOROR,      N_('Horror')),
	(_MV_DOBRODR,    N_('Adventure')),
	(_MV_ANIMAK,     N_('Animation')),
	(_MV_HISTORICKY, N_('Historical / War')),
	(_MV_WESTERN,    N_('Western')),
	(_MV_INE,        N_('Other')),
)

# DVB genre byte -> sub-category (when available in entry.genre)
_DVB_GENRE_TO_SUBCAT = {
	# 0x10 (16) = Movie/drama general - no further detail -> keyword fallback
	0x11: _MV_KRIMI,       # Detective/Thriller
	0x12: _MV_DOBRODR,     # Adventure/Western/War
	0x13: _MV_SCIFI,       # SF/Fantasy/Horror
	0x14: _MV_KOMEDIA,     # Comedy
	0x15: _MV_DRAMA,       # Soap/Melodrama/Folkloric
	0x16: _MV_ROMANTIKA,   # Romance
	0x17: _MV_HISTORICKY,  # Serious/Classical/Historical
	0x18: _MV_DRAMA,       # Adult — drama
}

# Keyword regex -> sub-category. The ORDER matters: high-specificity first
# (crime before drama etc.).
# The keywords are without diacritics and lowercase - the match runs against
# the stripped text (via _strip_accents_lower), so the re.IGNORECASE flag
# isn't needed.
# Horror keyword pattern - checked SEPARATELY against the title only.
# In the description it matched e.g. war films ("horrors of war"), so
# horror applies only when the word is in the title (not subtitle,
# not description). The other sub-genres match against the whole text - they
# are less prone to false positives.
_HORROR_TITLE_PATTERN = _re_dvr.compile(r'\b(horor|horror|desiv|hruz)')

# _KEYWORD_TO_SUBCAT without the horror pattern (moved above).
# More specific genres take precedence - historical,
# crime, sci-fi, animated first.
_KEYWORD_TO_SUBCAT = (
	(_re_dvr.compile(r'\b(detektiv|kriminal|krimi|thriller|vraz|policajn|vysetrov)'),
	 _MV_KRIMI),
	(_re_dvr.compile(r'\b(sci-?fi|sci\.\s?fi|fantasy|vedeckofant|vesmirn|mimozem|robot|kybern)'),
	 _MV_SCIFI),
	(_re_dvr.compile(r'\b(komedi|veselohra|humor|grotesk|sitcom)'),
	 _MV_KOMEDIA),
	(_re_dvr.compile(r'\b(romantick|milostn|romant)'),
	 _MV_ROMANTIKA),
	(_re_dvr.compile(r'\b(akcn|action|honic|prestrelk)'),
	 _MV_AKCNY),
	(_re_dvr.compile(r'\b(western|kovbo)'),
	 _MV_WESTERN),
	(_re_dvr.compile(r'\b(historick|valecn|vojensk|vojnov|histori)'),
	 _MV_HISTORICKY),
	(_re_dvr.compile(r'\b(dobrodruz|adventur|exped|cestopis)'),
	 _MV_DOBRODR),
	(_re_dvr.compile(r'\b(animovan|kreslen|animak|loutkov|cartoon|anime)'),
	 _MV_ANIMAK),
	(_re_dvr.compile(r'\b(drama|dramati)'),
	 _MV_DRAMA),
)


# --------------------------------------------------------------------------
# Sport sub-categories
# --------------------------------------------------------------------------
_SP_FUTBAL      = 'sp_futbal'
_SP_HOKEJ       = 'sp_hokej'
_SP_BASKETBAL   = 'sp_basketbal'
_SP_TENIS       = 'sp_tenis'
_SP_VOLEJBAL    = 'sp_volejbal'
_SP_HADZANA     = 'sp_hadzana'
_SP_ATLETIKA    = 'sp_atletika'
_SP_CYKLISTIKA  = 'sp_cyklistika'
_SP_MOTORSPORT  = 'sp_motorsport'
_SP_BOJOVE      = 'sp_bojove'
_SP_ZIMNE       = 'sp_zimne'
_SP_VODNE       = 'sp_vodne'
_SP_NEWS        = 'sp_news'
_SP_INE         = 'sp_ine'

_SPORT_SUBCAT_LABELS = (
	(_SP_FUTBAL,      N_('Football')),
	(_SP_HOKEJ,       N_('Hockey')),
	(_SP_BASKETBAL,   N_('Basketball')),
	(_SP_TENIS,       N_('Tennis')),
	(_SP_VOLEJBAL,    N_('Volleyball')),
	(_SP_HADZANA,     N_('Handball')),
	(_SP_ATLETIKA,    N_('Athletics')),
	(_SP_CYKLISTIKA,  N_('Cycling')),
	(_SP_MOTORSPORT,  N_('Motorsport')),
	(_SP_BOJOVE,      N_('Combat sports')),
	(_SP_ZIMNE,       N_('Winter sports')),
	(_SP_VODNE,       N_('Water sports')),
	(_SP_NEWS,        N_('Sports news')),
	(_SP_INE,         N_('Other')),
)

# Keyword -> sport sub-cat. The ORDER matters:
#   - Sport news first (sport news titles could match others too)
#   - Then explicit sport names (Basketball:, Volleyball:, Handball:)
#   - Then leagues and brands (UEFA, NHL, IIHF, ...)
#   - Least specific at the end
# keywords without diacritics - the text is normalized before the match
_SPORT_KEYWORD_TO_SUBCAT = (
	# Sport news - high priority before individual sport keywords
	(_re_dvr.compile(r'\b(sportovni\s+noviny|sportove\s+noviny|sport\s+news|'
	                 r'spravy\s+zo\s+sportu|sportovni\s+studio|sports?\s+report|'
	                 r'polední\s+sport|odpoledni\s+sport)'),
	 _SP_NEWS),
	# Ice hockey - IIHF, NHL, KHL, hockey, Olympic hockey
	(_re_dvr.compile(r'\b(hokej|hockey|nhl|iihf|khl|hokejov)'),
	 _SP_HOKEJ),
	# Combat sports before football because of "UFC"
	(_re_dvr.compile(r'\b(ufc|mma|oktagon|pml|kickbox|k-1|judo|karate|wrestl|'
	                 r'zapas|sumo|taekwon|grappling)'),
	 _SP_BOJOVE),
	(_re_dvr.compile(r'\bbox(er|ing|u|y)?\b'),
	 _SP_BOJOVE),
	# Football - UEFA, leagues, Premier League, Bundesliga, La Liga
	(_re_dvr.compile(r'\b(futbal|football|uefa|monacobet|nike\s+liga|niké\s+liga|'
	                 r'tipsport\s+liga|fortuna\s+liga|premier\s+league|bundesliga|'
	                 r'la\s+liga|champion(s)?\s+league|europa\s+league|conference\s+league|'
	                 r'ligue\s+1|serie\s+a\b|el\s+uefa|cl\s+uefa)'),
	 _SP_FUTBAL),
	# Basketball
	(_re_dvr.compile(r'\b(basketbal|basketbol|nba|euroliga\s+basketbal|sbl|wnba)'),
	 _SP_BASKETBAL),
	# Volleyball
	(_re_dvr.compile(r'\b(volejbal|volleyball)'),
	 _SP_VOLEJBAL),
	# Handball
	(_re_dvr.compile(r'\b(hadzana|handball)'),
	 _SP_HADZANA),
	# Tennis
	(_re_dvr.compile(r'\b(tenis|tennis|atp|wta|wimbledon|roland\s+garros|'
	                 r'us\s+open|australian\s+open|french\s+open)'),
	 _SP_TENIS),
	# Cycling
	(_re_dvr.compile(r'\b(cyklist|tour\s+de\s+france|giro\s+d|vuelta)'),
	 _SP_CYKLISTIKA),
	# Motorsport
	(_re_dvr.compile(r'\b(formula|formule|f1\b|motogp|wrc|rally|nascar|'
	                 r'moto2|moto3|velka\s+cena|grand\s+prix)'),
	 _SP_MOTORSPORT),
	# Winter sports - Olympics, skiing, biathlon, snowboard
	(_re_dvr.compile(r'\b(zoh|olympi.*zimn|zimn.*olympi|lyzov|lyziarsk|'
	                 r'biatlon|snowboard|sjazd|slalom|krasokorcul|cortina\s+2026|'
	                 r'milano\s+cortina)'),
	 _SP_ZIMNE),
	# Water sports
	(_re_dvr.compile(r'\b(kanoistik|plavan|plav(ec|ky)|jachting|surf|veslov|'
	                 r'kayaking|swimming|vodn[ey]\s+polo|vodne\s+slalom|'
	                 r'rychlostna\s+kanoistik)'),
	 _SP_VODNE),
	# Athletics
	(_re_dvr.compile(r'\b(atletik|atletic|athletics|maraton|marathon|'
	                 r'beh\s+na|skok\s+do|hod\s+ostepom|dialk)'),
	 _SP_ATLETIKA),
)


# Factory `_make_subgenre_fn(patterns, default)` returns a closure for the
# sub-genre classification of a top category. The public function names
# (_sport_subgenre, _news_subgenre, ...) are used in _SUBCAT_REGISTRY and
# in the UI flow.
def _make_subgenre_fn(patterns, default_subcat):
	"""Creates a subgenre classifier closure for the given keyword patterns +
	fallback subcat. The text for the classification is composed of disp_title +
	disp_subtitle + disp_description + channelname, normalized
	without diacritics and lowercase, then iterates over the regex patterns
	in order (order = priority)."""
	def _classify(entry):
		text = ((entry.get('disp_title') or '') + ' ' +
		        (entry.get('disp_subtitle') or '') + ' ' +
		        (entry.get('disp_description') or '') + ' ' +
		        (entry.get('channelname') or ''))
		if not text.strip():
			return default_subcat
		text = _strip_accents_lower(text)
		for pattern, subcat in patterns:
			if pattern.search(text):
				return subcat
		return default_subcat
	return _classify


_sport_subgenre = _make_subgenre_fn(_SPORT_KEYWORD_TO_SUBCAT, _SP_INE)


# ==========================================================================
# Sub-genres for the other top categories
# (News, Show, Children, Music, Arts, Documentaries, Hobby)
# ==========================================================================
# These categories need no DVB genre mapping (not defined
# for sub-genres of these top categories) nor channel-based hints (they can
# come from any channel). Only a keyword scan in title + subtitle +
# description + channelname. The keyword ORDER matters - specific first.
# ==========================================================================

# -------- News --------
_NW_HLAVNE      = 'nw_hlavne'        # Main news bulletins
_NW_POLITIKA    = 'nw_politika'      # Political discussions, commentary
_NW_KRIMI       = 'nw_krimi'         # Crime news, investigative
_NW_MAGAZINY    = 'nw_magaziny'      # News magazines
_NW_POCASIE     = 'nw_pocasie'       # Weather
_NW_INE         = 'nw_ine'

_NEWS_SUBCAT_LABELS = (
	(_NW_HLAVNE,    N_('Main news')),
	(_NW_POLITIKA,  N_('Politics / Discussion')),
	(_NW_KRIMI,     N_('Crime / Reports')),
	(_NW_MAGAZINY,  N_('Magazines / Lifestyle')),
	(_NW_POCASIE,   N_('Weather')),
	(_NW_INE,       N_('Other')),
)

_NEWS_KEYWORD_TO_SUBCAT = (
	(_re_dvr.compile(r'\b(pocasi|predpoved|predpovid)'),
	 _NW_POCASIE),
	(_re_dvr.compile(r'\b(krimi\s+noviny|reporter|reportaz|investigativ|'
	                 r'tajomstv|kriminal(ne)?\s+sprav|cernin)'),
	 _NW_KRIMI),
	(_re_dvr.compile(r'\b(politik|diskusia|diskuse|debata|otazk|otazky\s+vaclava|'
	                 r'studio\s+6|o\s+5\s+minut\s+12|polemika|interview\s+plus|'
	                 r'partia|sobotne\s+dial)'),
	 _NW_POLITIKA),
	(_re_dvr.compile(r'\b(magazin|spravodajsky\s+magazin|reflex\b|'
	                 r'7\s+dni|plus\s+7|fokus|profil|lifestyle)'),
	 _NW_MAGAZINY),
	(_re_dvr.compile(r'\b(noviny|sprav[yi]|udalosti|hlavni\s+sprav|hlavne\s+sprav|'
	                 r'tv\s+noviny|112\b|noviny\s+plus|teleráno|telerano|'
	                 r'spravy\s+rtvs|sledovanie\s+spravodajstv|spravodajstv)'),
	 _NW_HLAVNE),
)


_news_subgenre = _make_subgenre_fn(_NEWS_KEYWORD_TO_SUBCAT, _NW_INE)


# -------- Show --------
_SH_REALITY     = 'sh_reality'       # Reality show
_SH_TALK        = 'sh_talk'          # Talk show
_SH_SUTAZ       = 'sh_sutaz'         # Competition shows - talent
_SH_KUCHARSKE   = 'sh_kucharske'     # Cooking shows
_SH_ZABAVA      = 'sh_zabava'        # Humor, satire, variety
_SH_MAGAZINY    = 'sh_magaziny'      # Magazines
_SH_INE         = 'sh_ine'

_SHOW_SUBCAT_LABELS = (
	(_SH_REALITY,    N_('Reality show')),
	(_SH_SUTAZ,      N_('Competition shows / Talents')),
	(_SH_KUCHARSKE,  N_('Cooking shows')),
	(_SH_TALK,       N_('Talk show')),
	(_SH_ZABAVA,     N_('Entertainment / Comedy')),
	(_SH_MAGAZINY,   N_('Magazines')),
	(_SH_INE,        N_('Other')),
)

_SHOW_KEYWORD_TO_SUBCAT = (
	# Cooking first ("show" in the text would catch them)
	(_re_dvr.compile(r'\b(kucharsk|masterchef|hell\'?s\s+kitchen|'
	                 r'ano,?\s+sefe|jamie\s+oliver|recept|kuchar|kucharka|'
	                 r'gordon\s+ramsay)'),
	 _SH_KUCHARSKE),
	# Reality show
	(_re_dvr.compile(r'\b(reality\s?show|farmer|farma\b|survivor|big\s+brother|'
	                 r'rande|love\s+island|vyzva\b|prezit|hlada\s+sa|holky\s+z|'
	                 r'mama\s+ja\s+chcem)'),
	 _SH_REALITY),
	# Competitions / talent shows
	(_re_dvr.compile(r'\b(talent\b|x\s?factor|got\s+talent|the\s+voice|'
	                 r'superstar|tvoja\s+tvar|hviezda|dancing\s+with|'
	                 r'cesko\s+slovenska|stardance|let\'?s\s+dance)'),
	 _SH_SUTAZ),
	# Talk show
	(_re_dvr.compile(r'\b(talk\s?show|show\s+jana\s+krausa|late\s+night|'
	                 r'kraus\b|particka|cestou\s+necestou|vy(2|3|4)\s+show)'),
	 _SH_TALK),
	# Magazines (including lifestyle)
	(_re_dvr.compile(r'\b(magazin|reflex\b|zivot\s+v\s+luxuse|'
	                 r'plus\s+7\s+dni|5\s+proti\s+5|inkognito|klic|'
	                 r'lifestyle|polopate)'),
	 _SH_MAGAZINY),
	# Entertainment / humor
	(_re_dvr.compile(r'\b(zabavn|humor|estrad|skecz|stand-?up|parodi|'
	                 r'sranda|veselohra|kabaret|satira)'),
	 _SH_ZABAVA),
)


_show_subgenre = _make_subgenre_fn(_SHOW_KEYWORD_TO_SUBCAT, _SH_INE)


# -------- Children --------
_CH_ANIMAK      = 'ch_animak'        # Animated, cartoons
_CH_ROZPRAVKY   = 'ch_rozpravky'     # Fairy tales
_CH_VZDELAVAC   = 'ch_vzdelavac'     # Educational
_CH_FILMY       = 'ch_filmy'         # Children's movies
_CH_INE         = 'ch_ine'

_CHILDREN_SUBCAT_LABELS = (
	(_CH_ANIMAK,     N_('Animated / Cartoons')),
	(_CH_ROZPRAVKY,  N_('Fairy tales')),
	(_CH_VZDELAVAC,  N_('Educational')),
	(_CH_FILMY,      N_('Movies for children')),
	(_CH_INE,        N_('Other')),
)

_CHILDREN_KEYWORD_TO_SUBCAT = (
	(_re_dvr.compile(r'\b(rozpravk|pohadk|princ\b|princezn|'
	                 r'kralovstvo|carodej)'),
	 _CH_ROZPRAVKY),
	(_re_dvr.compile(r'\b(animovan|kreslen|loutkov|cartoon|anime|animak)'),
	 _CH_ANIMAK),
	(_re_dvr.compile(r'\b(kouzeln[aé]?\s+skolk|studio\s+kamar|vzdelavac|'
	                 r'vyuka|naucn|edukacn|do\s+skoly)'),
	 _CH_VZDELAVAC),
	(_re_dvr.compile(r'\b(detsk[yi]\s+film|pre\s+deti\s+film|family\s+film|'
	                 r'rodinny\s+film)'),
	 _CH_FILMY),
)


_children_subgenre = _make_subgenre_fn(_CHILDREN_KEYWORD_TO_SUBCAT, _CH_INE)


# -------- Music --------
_MU_KLASIKA     = 'mu_klasika'       # Classical music, opera
_MU_KONCERT     = 'mu_koncert'       # Concerts (pop/rock/jazz)
_MU_HITY        = 'mu_hity'          # Charts, pop shows
_MU_FOLK        = 'mu_folk'          # Folk, country
_MU_MAGAZINY    = 'mu_magaziny'      # Music magazines
_MU_INE         = 'mu_ine'

_MUSIC_SUBCAT_LABELS = (
	(_MU_KONCERT,   N_('Concerts')),
	(_MU_KLASIKA,   N_('Classical music / Opera')),
	(_MU_HITY,      N_('Charts / Pop')),
	(_MU_FOLK,      N_('Folk / Country / Traditional')),
	(_MU_MAGAZINY,  N_('Music magazines')),
	(_MU_INE,       N_('Other')),
)

_MUSIC_KEYWORD_TO_SUBCAT = (
	(_re_dvr.compile(r'\b(klasick[ay]\s+hudb|opera|symfoni|filharmon|'
	                 r'orchester|orchestr|arie|arij|koncert\s+klasick|smetanova|'
	                 r'ma\s+vlast)'),
	 _MU_KLASIKA),
	(_re_dvr.compile(r'\b(koncert\b|live\s+concert|tour\s+(world|live)|'
	                 r'mtv\s+live|unplugged)'),
	 _MU_KONCERT),
	(_re_dvr.compile(r'\b(folk\b|country|ludova\s+hudba|lidova\s+hudba|'
	                 r'cimbal|ludovk|lidovk|ciganska\s+hudba|folklor)'),
	 _MU_FOLK),
	(_re_dvr.compile(r'\b(hitparad|top\s+\d+|chart|charts|pop\b|popmusic|'
	                 r'pisnicky\s+z\s+obrazovky|videoklip)'),
	 _MU_HITY),
	(_re_dvr.compile(r'\b(hudobn[ye]\s+magaz|music\s+news|hudba\s+\d|hudobnik)'),
	 _MU_MAGAZINY),
)


_music_subgenre = _make_subgenre_fn(_MUSIC_KEYWORD_TO_SUBCAT, _MU_INE)


# -------- Arts / Culture --------
_AR_DIVADLO     = 'ar_divadlo'       # Theatre, opera
_AR_FILM        = 'ar_film'          # Film art, documentaries about film
_AR_VYTVARNE    = 'ar_vytvarne'      # Visual arts
_AR_LITERATURA  = 'ar_literatura'    # Literature, books
_AR_INE         = 'ar_ine'

_ARTS_SUBCAT_LABELS = (
	(_AR_DIVADLO,    N_('Theater')),
	(_AR_FILM,       N_('Film art')),
	(_AR_VYTVARNE,   N_('Fine arts / Painting')),
	(_AR_LITERATURA, N_('Literature / Books')),
	(_AR_INE,        N_('Other')),
)

_ARTS_KEYWORD_TO_SUBCAT = (
	(_re_dvr.compile(r'\b(divadl|theater|inscenace|cinohra|opera\s+plus|baletn|'
	                 r'cinoherni)'),
	 _AR_DIVADLO),
	(_re_dvr.compile(r'\b(vytvarn|malba|maliarstv|socharst|galeri|'
	                 r'umelci|umelec|art\s+(gallery|show)|vystav)'),
	 _AR_VYTVARNE),
	(_re_dvr.compile(r'\b(literatur|literar|knih[ay]|kniha\b|spisovate|'
	                 r'roman\b|prozaik|poezi|basen|kniznic)'),
	 _AR_LITERATURA),
	(_re_dvr.compile(r'\b(filmov[ey]\s+umen|filmov[ya]\s+klasik|filmovi\s+tvorco|'
	                 r'reziser|kameraman|filmari)'),
	 _AR_FILM),
)


_arts_subgenre = _make_subgenre_fn(_ARTS_KEYWORD_TO_SUBCAT, _AR_INE)


# -------- Documentaries / Education --------
_DC_PRIRODA     = 'dc_priroda'       # Nature, animals
_DC_HISTORIA    = 'dc_historia'      # History, archaeology
_DC_VEDA        = 'dc_veda'          # Science, technology, space
_DC_CESTOPIS    = 'dc_cestopis'      # Travel, geography
_DC_SPOLOCNOST  = 'dc_spolocnost'    # Society, economy, politics
_DC_OSOBNOSTI   = 'dc_osobnosti'     # Biographies, portraits
_DC_INE         = 'dc_ine'

_DOCS_SUBCAT_LABELS = (
	(_DC_PRIRODA,    N_('Nature / Animals')),
	(_DC_HISTORIA,   N_('History / Archaeology')),
	(_DC_VEDA,       N_('Science / Technology / Space')),
	(_DC_CESTOPIS,   N_('Travel / Geography')),
	(_DC_SPOLOCNOST, N_('Society / Politics')),
	(_DC_OSOBNOSTI,  N_('Personalities / Biography')),
	(_DC_INE,        N_('Other')),
)

_DOCS_KEYWORD_TO_SUBCAT = (
	(_re_dvr.compile(r'\b(prirod|zviera|zvire|zivocich|zivocisn|'
	                 r'fauna|flora|narodny\s+park|narodni\s+park|safari|'
	                 r'ocean|dzungla|jerab|orel|sokol|tiger|delfin|velryba|'
	                 r'animal\s+planet|kralovstvo\s+divociny|kralovstvi\s+divociny)'),
	 _DC_PRIRODA),
	(_re_dvr.compile(r'\b(histori|dejiny|stredovek|stredovek|archeo|'
	                 r'antick|stara\s+civiliza|imperi|cisar|kral|'
	                 r'pyramid|rimsk|grecka\s+civi|stredovek)'),
	 _DC_HISTORIA),
	(_re_dvr.compile(r'\b(veda|vedeck|fyzik|chemi|biolog|'
	                 r'matematik|technika|technolog|vesmir|kozmos|'
	                 r'planeta|nasa|esa\s+\w|raketa|vynalez|umela\s+inteligenci)'),
	 _DC_VEDA),
	(_re_dvr.compile(r'\b(cestopis|cesty|cestou\s+necestou|krajiny|cestovate|'
	                 r'expedici|expedice|geografi|narody\s+sveta)'),
	 _DC_CESTOPIS),
	(_re_dvr.compile(r'\b(biografi|portret\s+osob|osobnost|zivotopis|zivot\s+a\s+dielo|'
	                 r'pamati|memoare|spomienky\s+na|zivot\s+a\s+\w)'),
	 _DC_OSOBNOSTI),
	(_re_dvr.compile(r'\b(spoloc|spolecn|ekonom|politick[ay]\s+dokum|kapitalizm|'
	                 r'globali|investigativ\s+dokum|chudoba|migra|trzn[ay]\s+ekonomik)'),
	 _DC_SPOLOCNOST),
)


_docs_subgenre = _make_subgenre_fn(_DOCS_KEYWORD_TO_SUBCAT, _DC_INE)


# -------- Leisure / Hobby --------
_HB_ZAHRADA     = 'hb_zahrada'       # Garden
_HB_BYVANIE     = 'hb_byvanie'       # Housing, renovations
_HB_VARENIE     = 'hb_varenie'       # Cooking (hobby - not a show)
_HB_AUTO        = 'hb_auto'          # Cars, motorbikes, technology
_HB_CESTOVANIE  = 'hb_cestovanie'    # Travel
_HB_ZDRAVIE     = 'hb_zdravie'       # Health, lifestyle, fitness
_HB_DIY         = 'hb_diy'           # DIY
_HB_INE         = 'hb_ine'

_HOBBY_SUBCAT_LABELS = (
	(_HB_ZAHRADA,    N_('Garden')),
	(_HB_BYVANIE,    N_('Living / Renovation')),
	(_HB_VARENIE,    N_('Cooking / Recipes')),
	(_HB_AUTO,       N_('Auto / Moto')),
	(_HB_CESTOVANIE, N_('Travel')),
	(_HB_ZDRAVIE,    N_('Health / Fitness')),
	(_HB_DIY,        N_('DIY / Crafts')),
	(_HB_INE,        N_('Other')),
)

_HOBBY_KEYWORD_TO_SUBCAT = (
	(_re_dvr.compile(r'\b(zahrad|kvetin|sklenik|tri\s+v\s+zahrade|'
	                 r'okrasn[ay]\s+rastlin)'),
	 _HB_ZAHRADA),
	(_re_dvr.compile(r'\b(byvan|interier|renovac|architektur|'
	                 r'rekonstruk|nabytk|kuchyna\s+(snov|sna|dizajn)|bydleni)'),
	 _HB_BYVANIE),
	(_re_dvr.compile(r'\b(varen|recept|jedl[oa]|kuchar(stvo|ka|i)?|'
	                 r'peciem|s\s+kuchar|kucharka|babickovy)'),
	 _HB_VARENIE),
	(_re_dvr.compile(r'\b(auto\b|moto\b|automobil|motorka|automotive|'
	                 r'autosalon|garaz)'),
	 _HB_AUTO),
	(_re_dvr.compile(r'\b(cestovan|cestujeme|destinac|hotel\s+test|'
	                 r'vylety|vylet\s+po|destination|on\s+the\s+road|cestopis|'
	                 r'z\s+metropol)'),
	 _HB_CESTOVANIE),
	(_re_dvr.compile(r'\b(zdrav[ie]\s+|fitness|cvicen|wellness|'
	                 r'beh\s+v\s+meste|zivotospravu|chudnut)'),
	 _HB_ZDRAVIE),
	(_re_dvr.compile(r'\b(kutil|diy\b|hand\s+made|vlastnorucn|svojpomocn|'
	                 r'workshop|tvorime|dilna)'),
	 _HB_DIY),
)


_hobby_subgenre = _make_subgenre_fn(_HOBBY_KEYWORD_TO_SUBCAT, _HB_INE)


# --------------------------------------------------------------------------
# Title corpus
# --------------------------------------------------------------------------
# Static corpus of movies and series in every genre + localized sk/cs
# translations. The classifier asks the corpus BEFORE the keyword scan - a title-based
# match is more reliable than a "drama" keyword in the description.
#
# Corpus file: resources/title_genre_corpus.json relative to provider.py.
# Loaded lazily on the first call. No I/O when the corpus is missing (graceful fallback).
_CORPUS_CODE_TO_SUBCAT = {
	'ak': _MV_AKCNY,
	'ko': _MV_KOMEDIA,
	'kr': _MV_KRIMI,
	'dr': _MV_DRAMA,
	'sf': _MV_SCIFI,
	'ro': _MV_ROMANTIKA,
	'ho': _MV_HOROR,
	'do': _MV_DOBRODR,
	'an': _MV_ANIMAK,
	'hi': _MV_HISTORICKY,
	'we': _MV_WESTERN,
}

_CORPUS_STATE = {
	'loaded': False,
	'titles': {},    # normalized_title -> subcat constant
	'load_error': None,
	'meta': None,
}


def _corpus_path():
	"""Returns the absolute path to the corpus JSON file.

	provider.py is in plugin_video_tvheadend/, the corpus is in
	plugin_video_tvheadend/resources/.
	"""
	here = os.path.dirname(os.path.abspath(__file__))
	return os.path.join(here, 'resources', 'title_genre_corpus.json')


def _load_corpus_if_needed():
	"""Lazy corpus loading. Idempotent - called before every lookup."""
	if _CORPUS_STATE['loaded']:
		return
	_CORPUS_STATE['loaded'] = True  # set early - one load attempt, no retry loop
	path = _corpus_path()
	try:
		with io.open(path, 'r', encoding='utf-8') as f:
			data = json.load(f)
	except (IOError, OSError):
		_CORPUS_STATE['load_error'] = 'corpus file not found: %s' % path
		return
	except (ValueError,) as e:
		_CORPUS_STATE['load_error'] = 'corpus load failed: %s' % e
		return

	raw_titles = (data.get('titles') if isinstance(data, dict) else None) or {}
	out = {}
	for k, code in raw_titles.items():
		sub = _CORPUS_CODE_TO_SUBCAT.get(code)
		# json keys are unicode on py2 - a check for `str` skipped the whole corpus there
		if sub is None or not isinstance(k, type(u'')):
			continue
		if k:
			out[k] = sub
	_CORPUS_STATE['titles'] = out
	_CORPUS_STATE['meta'] = data.get('_meta') if isinstance(data, dict) else None

	try:
		_log('title corpus loaded: %d entries' % len(out))
	except Exception:
		pass


# Regex removing the "(YYYY)" suffix - corpus titles don't have it.
_TITLE_YEAR_SUFFIX = _re_dvr.compile(r'\s*\(\s*(?:19|20)\d{2}\s*\)\s*$')


def _canonical_title_for_corpus(title):
	"""Normalizes a title for the corpus lookup. Must match the normalization
	used when creating the corpus JSON."""
	if not title:
		return ''
	t = _strip_tech_markers(title)
	t = _series_canonical_title(t)
	t = _TITLE_YEAR_SUFFIX.sub('', t).strip()
	return _strip_accents_lower(t)


def _corpus_subgenre_match(entry):
	"""Returns the subcat constant when the title matches in the corpus, otherwise None."""
	_load_corpus_if_needed()
	titles = _CORPUS_STATE['titles']
	if not titles:
		return None
	title = entry.get('disp_title') or ''
	key = _canonical_title_for_corpus(title)
	if not key:
		return None
	return titles.get(key)


# --------------------------------------------------------------------------
# Registry: maps top_cat -> (labels, subgenre_fn)
# Used in archive_by_category to decide whether to add a sub-genre menu
# --------------------------------------------------------------------------
_SUBCAT_REGISTRY = {
	_CAT_FILM:           (_MOVIE_SUBCAT_LABELS,    None),   # special - see archive
	_CAT_SERIAL:         (_MOVIE_SUBCAT_LABELS,    None),   # special - see archive
	_CAT_SPORT:          (_SPORT_SUBCAT_LABELS,    _sport_subgenre),
	_CAT_SPRAVODAJSTVO:  (_NEWS_SUBCAT_LABELS,     _news_subgenre),
	_CAT_SHOW:           (_SHOW_SUBCAT_LABELS,     _show_subgenre),
	_CAT_DETSKE:         (_CHILDREN_SUBCAT_LABELS, _children_subgenre),
	_CAT_HUDBA:          (_MUSIC_SUBCAT_LABELS,    _music_subgenre),
	_CAT_UMENIE:         (_ARTS_SUBCAT_LABELS,     _arts_subgenre),
	_CAT_DOKUMENTY:      (_DOCS_SUBCAT_LABELS,     _docs_subgenre),
	_CAT_HOBBY:          (_HOBBY_SUBCAT_LABELS,    _hobby_subgenre),
}


def _movie_subgenre(entry):
	"""Returns the sub-category for a movie/series.

	Logic:
	1. DVB genre byte (when available) -> primary signal
	2. Title corpus match (~1945 hand-curated titles) -> confident sub-genre.
	   Covers sci-fi franchises (Dune, Star Wars, Matrix, Avatar, Marvel/DC,
	   Terminator, etc.) + other genres.
	3. Keyword scan title + subtitle + description → secondary signal
	4. Horror - only in the title (otherwise war films in the description
	   ended up in Horror)
	5. Otherwise _MV_INE
	"""
	# 1) DVB genre check
	for g in (entry.get('genre') or []):
		try:
			g = int(g)
		except (ValueError, TypeError):
			continue
		sub = _DVB_GENRE_TO_SUBCAT.get(g)
		if sub:
			return sub

	# 2) Title corpus lookup
	corpus_sub = _corpus_subgenre_match(entry)
	if corpus_sub is not None:
		return corpus_sub

	# 3) More specific keyword scan
	text = ((entry.get('disp_title') or '') + ' ' +
	        (entry.get('disp_subtitle') or '') + ' ' +
	        (entry.get('disp_description') or ''))
	if not text.strip():
		return _MV_INE
	text = _strip_accents_lower(text)
	for pattern, subcat in _KEYWORD_TO_SUBCAT:
		if pattern.search(text):
			return subcat

	# 4) Horror - only in the title
	title_only = _strip_accents_lower(entry.get('disp_title') or '')
	if title_only and _HORROR_TITLE_PATTERN.search(title_only):
		return _MV_HOROR

	return _MV_INE


# --------------------------------------------------------------------------
# Channel-based hints
# --------------------------------------------------------------------------
# Some channels have an unambiguous genre orientation - it is more
# reliable than the DVB content_type, which broadcasters sometimes
# fill in wrongly. Substring match in channelname (case-insensitive).
_CHANNEL_TOP_HINTS = (
	# Children channels
	('ct :d',       _CAT_DETSKE),
	('ct d-art',    _CAT_DETSKE),
	('ct d/art',    _CAT_DETSKE),
	('decko',       _CAT_DETSKE),
	('jojko',       _CAT_DETSKE),
	('minimax',     _CAT_DETSKE),
	('cartoon',     _CAT_DETSKE),
	('disney',      _CAT_DETSKE),
	('nick',        _CAT_DETSKE),
	('boomerang',   _CAT_DETSKE),
	('baby tv',     _CAT_DETSKE),
	('duck tv',     _CAT_DETSKE),
	# Sport - substring 'sport' catches all sport channels
	('sport',       _CAT_SPORT),
	('eurosport',   _CAT_SPORT),
	('digi sport',  _CAT_SPORT),
	('nova sport',  _CAT_SPORT),
	('o2 sport',    _CAT_SPORT),
	# News
	('cnn',         _CAT_SPRAVODAJSTVO),
	('bbc news',    _CAT_SPRAVODAJSTVO),
	('bbc world',   _CAT_SPRAVODAJSTVO),
	('ta3',         _CAT_SPRAVODAJSTVO),
	('ct24',        _CAT_SPRAVODAJSTVO),
	('ct 24',       _CAT_SPRAVODAJSTVO),
	('euronews',    _CAT_SPRAVODAJSTVO),
	# Music
	('ocko',        _CAT_HUDBA),
	('now 80',      _CAT_HUDBA),
	('now 90',      _CAT_HUDBA),
	('now rock',    _CAT_HUDBA),
	('mtv',         _CAT_HUDBA),
	('vh1',         _CAT_HUDBA),
	('mezzo',       _CAT_HUDBA),
	# Documentary channels.
	# Broadcasters often tag content on these channels as ct=1
	# (Movie/Drama) or ct=2 (News), which isn't accurate - the vast majority
	# is documentary. For ct=0/1/2/9 the doc channel hint wins
	# (handled in _determine_top_cat). For ct=3-10 the explicit DVB tag
	# (Sport/Music/Show) stays - sport news on a doc channel makes sense
	# to classify by the DVB tag, not as documentary.
	('discovery',         _CAT_DOKUMENTY),
	('viasat history',    _CAT_DOKUMENTY),
	('viasat explore',    _CAT_DOKUMENTY),
	('viasat nature',     _CAT_DOKUMENTY),
	('viasat true crime', _CAT_DOKUMENTY),
	('national geographic', _CAT_DOKUMENTY),
	('nat geo',           _CAT_DOKUMENTY),
	('spektrum',          _CAT_DOKUMENTY),
	('animal planet',     _CAT_DOKUMENTY),
	('history channel',   _CAT_DOKUMENTY),
	('history hd',        _CAT_DOKUMENTY),
	('bbc earth',         _CAT_DOKUMENTY),
	('bbc knowledge',     _CAT_DOKUMENTY),
	('love nature',       _CAT_DOKUMENTY),
	('docubox',           _CAT_DOKUMENTY),
	('crime+investigation', _CAT_DOKUMENTY),
	('crime + investigation', _CAT_DOKUMENTY),
	# Crime channels - strong hint for the Movies/Series sub-genre
	# (HANDLED in _channel_subgenre_hint below, not here - that is a sub override)
)

# Channel name -> movie/series sub-genre hint (stronger than the keyword scan)
_CHANNEL_SUBCAT_HINTS = (
	('krimi',       _MV_KRIMI),       # crime channels
	('action',      _MV_AKCNY),       # action channels
	('romantica',   _MV_ROMANTIKA),   # romance channels
	('romantika',   _MV_ROMANTIKA),
	('comedy',      _MV_KOMEDIA),     # comedy channels
	('cinema',      None),             # generic movie channels
	('horror',      _MV_HOROR),
	('history',     _MV_HISTORICKY),
)


def _channel_top_hint(entry):
	"""Returns the top-level category based on channelname, or None.

	Normalized via _strip_accents_lower, because the hints are written without
	diacritics, so real channel names with diacritics match too.
	"""
	ch = _strip_accents_lower(entry.get('channelname') or '')
	if not ch:
		return None
	for substring, cat in _CHANNEL_TOP_HINTS:
		if substring in ch:
			return cat
	return None


def _channel_subgenre_hint(entry):
	"""Returns the sub-category based on channelname, or None.
	Same normalization as in _channel_top_hint."""
	ch = _strip_accents_lower(entry.get('channelname') or '')
	if not ch:
		return None
	for substring, subcat in _CHANNEL_SUBCAT_HINTS:
		if substring in ch:
			return subcat
	return None


# --------------------------------------------------------------------------
# Series detection
# --------------------------------------------------------------------------
# Keywords in the description that indicate a series (Czech/Slovak)
_SERIES_KEYWORDS = ('seriál', 'série', ' díl ', 'epizoda', 'epizóda',
                    'season ', 'episode ')


def _is_series_entry(entry):
	"""True when the entry is a series (based on any available signal).

	Detects 4 patterns:
	  1) "25/31 ..." in the subtitle (old broadcaster format)
	  2) "...(N)" suffix in the title where N isn't a year
	  3) episode_disp non-empty (TVH has explicit episode info)
	  4) series/episode keyword in the description
	"""
	subtitle = (entry.get('disp_subtitle') or '').strip()
	if _SUBTITLE_SERIES_PATTERN.match(subtitle):
		return True

	title = (entry.get('disp_title') or '').strip()
	if _has_episode_suffix(title):
		return True

	if entry.get('episode_disp'):
		return True

	desc = ((entry.get('disp_description') or '') + ' ' + subtitle).lower()
	for kw in _SERIES_KEYWORDS:
		if kw in desc:
			return True

	return False


# --------------------------------------------------------------------------
# Fallback keyword guess for Other (ct=0 or 11)
# --------------------------------------------------------------------------
_FALLBACK_KEYWORD_TO_TOP = (
	# Sport
	(_re_dvr.compile(r'\b(futbal|hokej|tenis|golf|formula|f1|oktagon|liga|'
	                 r'majstrov|olympi|rally|cyklist|atletik|box|wrestlin|'
	                 r'biatlon|lyzovan|sjazd|mma|ufc|pml)'),
	 _CAT_SPORT),
	# News
	(_re_dvr.compile(r'\b(spravodajstvo|sprav[yi]|udalosti|aktualn|reporter|noviny\s+tv|'
	                 r'tv\s+noviny|pocasi|uvodnik)'),
	 _CAT_SPRAVODAJSTVO),
	# Children - only explicit children markers + specific show formats
	# (a generic pattern matched e.g. home renovation shows).
	(_re_dvr.compile(r'\b(rozpravk|pohadk|pre\s+deti|pro\s+deti|pre\s+najmens|'
	                 r'kreslen[ay]|animovan[ay]|loutkov[ay]|'
	                 r'byl\s+jednou\s+jeden|fidlibum|miniatel|trpaslic|'
	                 r'labkov[aá]\s+patrol)'),
	 _CAT_DETSKE),
	# Music
	(_re_dvr.compile(r'\b(koncert|hudba|hudobn|hudebni|spevok|zpevak|spevak|'
	                 r'piesn|pisni|pop\s|rock\s|metal\s|klasick)'),
	 _CAT_HUDBA),
	# Show (sk/cz reality/talk/cooking formats)
	(_re_dvr.compile(r'\b(magazin|talk\s?show|\bshow\b|soutez|sutaz|'
	                 r'reality\s?show|farmer|farma|zabavn|estrada|kucharsk|'
	                 r'zamena\s+manzeliek|nebezpecne\s+vztahy|jak\s+to\s+dopadl|'
	                 r'intim\s+s\s|prima\s+pauza|najlepsie\s+viraln|'
	                 r'extremne\s+pripad|dokonaly\s+sef|utajeny\s+sef|spriznene\s+duse|'
	                 r'v\s+siedmom\s+nebi|poklad\s+z\s+pud|jak\s+se\s+stavi\s+sen|'
	                 r'ano\s+sefe|top\s+gear|masterchef|babicovy\s+tip|'
	                 r'varime\s+s|vareni\s+s|recept[aá]r|recepta?\s+prima|'
	                 r'babica\s+vs|co\s+bude\s+dnes\s+k\s+vecer|nase\s+zlepsovak|'
	                 r'afery\s+-?\s*neuver|rodinna\s+firma|vip\s+svet|na\s+plac|'
	                 r'exkluziv|zachranari|u\s+tebe\s+nebo\s+u\s+me|'
	                 r'nedorucena\s+tajemstv)'),
	 _CAT_SHOW),
	# Hobby (home/garden/design)
	(_re_dvr.compile(r'\b(byvani[ae]?|byvanie|zahrad[ay]|zahradka|'
	                 r'navrhar|dizajn\s+|design\s+interier|'
	                 r'remeselni|stolarsk|truhlarsk|rybarsk[ay])'),
	 _CAT_HOBBY),
	# Documentaries
	(_re_dvr.compile(r'\b(dokument|documentary|prirod|history|'
	                 r'vesmir|national\s+geographic|discovery)'),
	 _CAT_DOKUMENTY),
)


def _guess_top_category_from_keywords(entry):
	"""For entries with ct=0 or ct=11 (undefined) try to determine the top-level
	category via keywords in title + subtitle + description + channelname.
	"""
	text = ((entry.get('disp_title') or '') + ' ' +
	        (entry.get('disp_subtitle') or '') + ' ' +
	        (entry.get('disp_description') or '') + ' ' +
	        (entry.get('channelname') or ''))
	if not text.strip():
		return _CAT_INE
	text = _strip_accents_lower(text)
	for pattern, cat in _FALLBACK_KEYWORD_TO_TOP:
		if pattern.search(text):
			return cat
	return _CAT_INE


# --------------------------------------------------------------------------
# Main classification function
# --------------------------------------------------------------------------
def _classify_dvr_entry(entry):
	"""Returns (top_cat, sub_cat).

	sub_cat can be None when top_cat has no sub-genres. Otherwise it is one
	of the _MV_* / _SP_* / _NW_* / _SH_* / _CH_* / _MU_* / _AR_* / _DC_* / _HB_*
	identifiers.

	Signal priority for the Movies/Series subcat:
	  1. Title corpus match (~1945 titles) - wins even over the channel
	     subgenre hint (Dune on an action channel stays sci-fi).
	  2. Channel sub-genre hint (crime channel -> crime)
	  3. DVB genre byte + keyword scan (_movie_subgenre)
	  4. IMDb lookup as the last fallback (opt-in)
	"""
	# Determine the top category first
	top = _determine_top_cat(entry)

	if top == _CAT_FILM or top == _CAT_SERIAL:
		# Title corpus beats the channel hint (known title = strong signal).
		# Covers sci-fi franchises (Dune, Star Wars, ...) and other genres.
		corpus_sub = _corpus_subgenre_match(entry)
		if corpus_sub is not None:
			return top, corpus_sub

		# The channel hint takes precedence over the DVB/keyword scan
		sub = _channel_subgenre_hint(entry)
		if sub is None:
			sub = _movie_subgenre(entry)
			# when movie_subgenre returned mv_ine, try the IMDb lookup as
			# the last fallback. Default OFF via the settings toggle
			# "online_metadata_lookup".
			if sub == _MV_INE:
				try:
					from . import imdb_lookup as _imdb
					_, imdb_sub = _imdb.lookup(entry)
					if imdb_sub is not None:
						sub = imdb_sub
				except Exception:
					pass
		return top, sub

	# other categories with sub-genres via registry dispatch
	entry_cfg = _SUBCAT_REGISTRY.get(top)
	if entry_cfg and entry_cfg[1] is not None:
		# entry_cfg = (labels, subgenre_fn)
		sub = entry_cfg[1](entry)
		return top, sub

	# Categories without sub-genres (e.g. _CAT_INE)
	return top, None


def _determine_top_cat(entry):
	"""Helper: returns the top-level category for an entry.

	Logic:
	- content_type is an explicit DVB-SI Level 1 signal from the broadcaster -
	  takes precedence over the channel hint for ct=2-10 (the DVB tag is more accurate than
	  the channel name for Sport/Music/News/Show/Arts/Edu/Hobby).
	- For documentary channels the doc hint wins
	  even over ct=0/1/2/9, because broadcasters routinely mistag content as
	  Movie/Drama or News on these channels.
	- For ct=1 (Movie/Drama) and ct=0/5/11: the channel hint and series detection
	  make sense - a children's animated series channel should override the
	  generic Movie tag.
	- Returns a tuple (top_cat, reason_str) when diagnostics are ON, otherwise only top_cat.
	"""
	try:
		ct = int(entry.get('content_type') or 0)
	except Exception:
		ct = 0

	channel_top = _channel_top_hint(entry)

	# 1) Documentary channels override even ct=0/1/2/9 - broadcasters mistag
	#    content as Movie/Drama (ct=1) or News (ct=2). For ct=3-10 the doc hint
	#    does NOT win (explicitly tagged Sport/Music/Show is a specific program).
	if channel_top == _CAT_DOKUMENTY and ct in (0, 1, 2, 9):
		return _CAT_DOKUMENTY

	# 2) Explicit DVB-SI Level 1 (ct=2-10) - the broadcaster knows what was recorded, trust it.
	if ct in (2, 3, 4, 6, 7, 8, 9, 10):
		return _CT_TO_CAT_BASE[ct]

	# 3) Channel hint for categories where the channel name is an accurate signal
	#    (children/sport/music/news channel).
	if channel_top in (_CAT_DETSKE, _CAT_SPORT, _CAT_HUDBA, _CAT_SPRAVODAJSTVO):
		return channel_top

	# 4) Series detection before ct=1/5/0 - a series can have ct=1 (Movie/Drama).
	if _is_series_entry(entry):
		return _CAT_SERIAL

	# 5) ct=1 Movie/Drama -> movie
	if ct == 1:
		return _CAT_FILM

	# 6) ct=5 Children -> children
	if ct == 5:
		return _CAT_DETSKE

	# 7) Keyword fallback for ct=0/11 (undefined)
	guessed = _guess_top_category_from_keywords(entry)

	# 7b) Corpus-based top promotion.
	# When the entry would end up in _CAT_INE but the title is in the corpus,
	# it's promoted to _CAT_FILM (the corpus knows the movie/series sub-genre).
	if guessed == _CAT_INE:
		if _corpus_subgenre_match(entry) is not None:
			return _CAT_FILM

		# 7c) IMDb GraphQL lookup as the
		# last safety net before _CAT_INE. Default OFF via the settings
		# toggle "online_metadata_lookup". When enabled and IMDb returns a
		# top override (Reality-TV/Documentary/News/Sport/Music/
		# Talk-Show/Game-Show), use it. Otherwise when it returns a movie sub-genre,
		# promote the top to CAT_FILM. Otherwise -> other.
		try:
			from . import imdb_lookup as _imdb
			imdb_top, imdb_sub = _imdb.lookup(entry)
			if imdb_top is not None and imdb_top in _IMDB_TOP_TO_CAT:
				return _IMDB_TOP_TO_CAT[imdb_top]
			if imdb_sub is not None:
				return _CAT_FILM
		except Exception:
			pass  # graceful — never crash classification on network problem

	return guessed


# Map IMDb-derived top names to our _CAT_* constants. Kept here (not in
# imdb_lookup.py) to avoid a circular import between the two modules.
# Order: Shows / Documentaries / News / Sports / Music.
_IMDB_TOP_TO_CAT = {
	'show':           _CAT_SHOW,
	'dokumenty':      _CAT_DOKUMENTY,
	'spravodajstvo':  _CAT_SPRAVODAJSTVO,
	'sport':          _CAT_SPORT,
	'hudba':          _CAT_HUDBA,
	'detske':         _CAT_DETSKE,
}


def _dedup_dvr_entries(entries):
	"""Returns deduplicated entries - the newest of each (title, subtitle) group.

	TVH 7x24 autorec can record the same episode several times a day.
	The menu should show only one entry. Key: (disp_title, disp_subtitle[:80]).
	Of the duplicates the one with the highest _ts (newest recording) stays.
	"""
	by_key = {}
	for e in entries:
		title = (e.get('disp_title') or '').strip()
		if not title:
			continue
		sub = (e.get('disp_subtitle') or '')[:80]
		key = (title, sub)
		prev = by_key.get(key)
		if prev is None or _ts(e) > _ts(prev):
			by_key[key] = e
	return list(by_key.values())


# Classification cache (60s TTL - same as the DVR cache). The cache dict belongs to the
# configuration profile (provider.pstate.dvr_classify_cache) - the recordings of two
# servers must not share it.
from ._common import _DVR_CLASSIFY_CACHE
_DVR_CLASSIFY_TTL_SEC = 60


def _invalidate_classify_cache(cache=None):
	if cache is None:
		cache = _DVR_CLASSIFY_CACHE
	cache['ts'] = 0
	cache['data'] = None


def _get_classified_dvr(entries, cache=None):
	"""Returns a tuple with classified data for the menu rendering.

	Args:
	    entries: list of DVR entries (provider.py gets them via its own cache
	             layer _get_dvr_finished_cached(tvh) and passes them here).

	Returns:
	    entries_by_top: {top_cat: [entry, ...]}  flat lists for non-Movies/Series
	    entries_by_subcat: {(top_cat, sub_cat): [entry, ...]}  for the Movies detail
	    counts: {top_cat: int}  for deciding whether to add an item to the root
	    series_by_canonical: {canonical_title: [entry, ...]}  for the Series detail
	    series_subcat_titles: {(top_cat, sub_cat): set(canonical_title)}
	                          for filtering the series list in a sub-genre

	Sort: all lists newest-first (key=_ts, reverse=True).
	Cache: 60s (the classification itself - the entries cache is handled by provider.py).
	"""
	now = int(time.time())
	cached = cache if cache is not None else _DVR_CLASSIFY_CACHE
	if cached['data'] and (now - cached['ts']) < _DVR_CLASSIFY_TTL_SEC:
		return cached['data']

	entries = _dedup_dvr_entries(entries or [])

	entries_by_top = {}
	entries_by_subcat = {}
	series_by_canonical = {}
	series_subcat_titles = {}

	for e in entries:
		top, sub = _classify_dvr_entry(e)
		entries_by_top.setdefault(top, []).append(e)
		if sub is not None:
			entries_by_subcat.setdefault((top, sub), []).append(e)

		if top == _CAT_SERIAL:
			title = (e.get('disp_title') or '').strip()
			if title:
				canonical = _series_canonical_title(title)
				if canonical:
					series_by_canonical.setdefault(canonical, []).append(e)
					if sub is not None:
						series_subcat_titles.setdefault(
							(top, sub), set()).add(canonical)

	# Sort: newest first
	for k in entries_by_top:
		entries_by_top[k].sort(key=_ts, reverse=True)
	for k in entries_by_subcat:
		entries_by_subcat[k].sort(key=_ts, reverse=True)
	for t in series_by_canonical:
		series_by_canonical[t].sort(key=_ts, reverse=True)

	counts = {cat: len(entries_by_top[cat]) for cat in entries_by_top}
	data = (entries_by_top, entries_by_subcat, counts,
	        series_by_canonical, series_subcat_titles)

	cached['ts'] = now
	cached['data'] = data
	return data
