"""Checks every message before anyone sees it.

1. Group rules from Mongo `settings/moderation` (editable without a redeploy):
   bannedWords (vulgar / abusive, English + Hinglish), competitors (other coachings' names),
   and for students: no links, no phone numbers, no WhatsApp/Telegram invites.
2. OpenAI's moderation model (free) for harassment, hate and sexual content.
   If it can't be reached in time the message is still checked by the rules above.

Self-harm signals are never silently blocked: the message goes through and admins are alerted,
because a student who says that needs a person to notice.
"""
from __future__ import annotations

import logging
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Optional

import requests

from . import settings
from .mongo import db

log = logging.getLogger(__name__)

DEFAULT_RULES = {
    "bannedWords": [
        # English
        "fuck", "fucker", "fucking", "bitch", "bastard", "asshole", "dick", "pussy", "slut", "whore",
        "motherfucker", "porn", "nude", "nudes", "sex chat",
        "fucked", "fucks", "fuk", "dickhead", "cunt", "cock", "boobs", "boob", "tits", "titties",
        "horny", "blowjob", "handjob", "sexy", "xxx", "onlyfans", "pornhub", "xvideos", "fap",
        "masturbate", "rape", "rapist", "nigga", "nigger", "retard", "bullshit",
        # Hinglish (common spellings; add more from Firebase: chatConfig/moderation/extraWords)
        "madarchod", "maderchod", "madarjaat", "mc", "mkc", "tmkc", "behenchod", "behnchod", "bc",
        "bhenchod", "benchod", "bkl", "chutiya", "chutiye", "chutiyapa", "chutmarike", "chut", "chudai",
        "chodu", "lund", "lauda", "loda", "lavda", "lawda", "lavde", "lawde", "lodu", "gaand", "gand",
        "gandu", "gaandu", "randi", "raand", "randwa", "chinal", "chhinal", "bhadwa", "bhadwe", "bhadve",
        "harami", "haramzada", "haramzade", "haramkhor", "kamina", "kamine", "kutiya", "bhosdike",
        "bhosdi", "bhosda", "bhosdiwale", "bhosdiwala", "bsdk", "jhant", "jhaat", "jhaant", "jhantu",
        "jhaatu", "hijda", "hijde", "tatti", "suar",
        "teri maa ki", "teri ma ki", "teri behen ki", "maa chod", "behen chod",
    ],
    # Hindi in Devanagari (matched as written, with or without the dot under letters).
    "bannedWordsHindi": [
        "मादरचोद", "मादरचोत", "बहनचोद", "बहिनचोद", "भेनचोद", "चूतिया", "चुतिया", "चूत", "लंड", "लौड़ा", "लौडा",
        "लोड़ा", "लोडा", "गांड", "गाँड", "गांडू", "रंडी", "भोसड़ी", "भोसडी", "भोसड़ीके", "भोसडीके", "हरामी",
        "हरामजादा", "हरामज़ादा", "कमीना", "कमीने", "भड़वा", "भडवा", "छिनाल", "कुतिया", "चुदाई", "झांट", "झाँट",
        "तेरी माँ की", "तेरी मां की", "तेरी बहन की",
    ],
    # Not blocked: these make admins look at the chat at once (a student may need help).
    "selfHarmPhrases": [
        "kill myself", "want to die", "end my life", "suicide", "suicidal", "cut myself",
        "marna chahta", "marna chahti", "mar jaunga", "mar jaungi", "jeena nahi", "khudkushi", "aatmahatya",
        "आत्महत्या", "खुदकुशी", "मरना चाहता", "मरना चाहती", "मर जाऊंगा", "मर जाऊंगी",
    ],
    "competitors": [
        "allen", "aakash", "physics wallah", "physicswallah", "pw app", "unacademy", "vedantu",
        "motion iit", "motion kota", "fiitjee", "resonance", "narayana", "sri chaitanya",
        "byjus", "byju's", "infinity learn", "embibe", "doubtnut", "apni kaksha",
    ],
    # Always blocked, whatever is around them (skin tones don't matter).
    "bannedEmojis": ["🖕", "🔞"],
    # Fine alone (a fruit, sweat, a cheeky tongue); two of them together, or one with a "flirty"
    # face, read as sexual and are blocked.
    "suggestiveEmojis": ["🍆", "🍑", "💦", "👅", "🫦"],
    "suggestiveFaces": ["🥵", "😩", "😏", "🤤", "👄", "😈"],
    "blockLinksForStudents": True,
    "blockPhonesForStudents": True,
    "useAiModeration": True,
}

_LEET = str.maketrans({"0": "o", "1": "i", "3": "e", "4": "a", "5": "s", "7": "t", "8": "b", "9": "g",
                       "@": "a", "$": "s", "!": "i", "|": "i", "(": "c", "+": "t", "€": "e", "£": "l"})

# Letters from other alphabets that look like Latin ones ("fцck", "сhutiya" with a Cyrillic с,
# Greek "ρorn"): read as the Latin letter they imitate. Fancy fonts (𝐟𝐮𝐜𝐤, ⓕⓤⓒⓚ, ｆｕｃｋ) are
# undone by NFKC before this.
_CONFUSABLE = str.maketrans({
    # Cyrillic
    "а": "a", "в": "b", "е": "e", "ё": "e", "к": "k", "м": "m", "н": "h", "о": "o", "р": "p", "с": "c",
    "т": "t", "у": "y", "х": "x", "ѕ": "s", "і": "i", "ї": "i", "ј": "j", "ԁ": "d", "ӏ": "l", "ц": "u",
    "ч": "ch", "ш": "w", "щ": "w", "п": "n", "л": "l", "г": "r", "д": "d", "з": "3", "и": "u", "й": "u",
    "А": "a", "В": "b", "Е": "e", "К": "k", "М": "m", "Н": "h", "О": "o", "Р": "p", "С": "c", "Т": "t",
    "У": "y", "Х": "x", "Ѕ": "s", "І": "i", "Ј": "j",
    # Greek
    "α": "a", "β": "b", "γ": "y", "ε": "e", "η": "n", "ι": "i", "κ": "k", "ν": "v", "ο": "o", "ρ": "p",
    "τ": "t", "υ": "u", "χ": "x", "ω": "w", "μ": "u", "ς": "s", "σ": "o",
    "Α": "a", "Β": "b", "Ε": "e", "Η": "h", "Ι": "i", "Κ": "k", "Μ": "m", "Ν": "n", "Ο": "o", "Ρ": "p",
    "Τ": "t", "Υ": "y", "Χ": "x", "Ζ": "z",
    # Latin look-alikes NFKD leaves alone
    "ı": "i", "ł": "l", "ø": "o", "ß": "ss", "æ": "ae", "ð": "d", "þ": "p", "¡": "i", "µ": "u", "ƒ": "f",
})

_VOWELS = set("aeiouy")
_URL = re.compile(
    r"(https?://|www\.|t\.me/|wa\.me/|chat\.whatsapp"
    r"|\b[a-z0-9-]+\.(com|in|net|org|io|me|app|link|ly|co|xyz|us|gg|edu|gov|ai|tv|to|cc|info|biz|live|site|online|page|dev|club|tech|store)\b"
    r"|\b[a-z0-9-]+\.[a-z]{2,6}/\S+)",            # any site with a path: zoom.us/j/123, meet.new/abc
    re.I)
_PHONE = re.compile(r"(?<!\d)(?:\+?91[\s-]?)?[6-9](?:[\s-]?\d){9}(?!\d)")
# Links that pull students out of the group (WhatsApp/Telegram/Discord invites, Instagram):
# blocked for students even when links are allowed.
_INVITE_LINK = re.compile(
    r"(chat\.whatsapp\.com|whatsapp\.com/channel|wa\.me/|t\.me/|telegram\.(me|dog)/|discord\.(gg|com/invite)"
    r"|instagram\.com|instagr\.am|snapchat\.com|join\.skype\.com)", re.I)
_INVITE = re.compile(r"\b(whatsapp|telegram|insta(gram)?|snapchat|discord)\s*(group|grp|channel|id|link|pe|par|me)\b", re.I)
# The same, read on the cleaned-up text ("w h a t s a p p", "whatsap", "insta pe add karo",
# "dm me on ig", "add me on snap"): the app names, how they are misspelt, and the words around them.
_APPS = (r"(?:wh?ats?\s?a+p+|wh?ts?a?p+|wtsp|wp|telegr?a?m|tele\s?gram|tg|insta(?:gram)?|ig|snap(?:chat)?"
         r"|discord|dc)")
_INVITE_LOOSE = re.compile(
    r"\b" + _APPS + r"\s*(?:group|grp|channel|chnl|id|link|pe|pr|par|me|number|num|no|handle|username|user|account|acc"
    r"|add|dm|msg|message|kar|karo|krdo|kardo|join|follow|aaja|aao)\b"
    r"|\b(?:add|dm|msg|message|text|ping|follow|join|contact|connect|baat)\s*(?:me|karo|kar|kr|krna|karna)?\s*"
    r"(?:on|pe|par|pr|in)\s*" + _APPS + r"\b"
    r"|\b(?:my|mera|meri|apna|apni)\s*" + _APPS + r"\b", re.I)
_HANDLE = re.compile(r"(?<![\w.])@[a-z0-9_.]{3,30}\b", re.I)
_APP_WORD = re.compile(r"\b" + _APPS + r"\b", re.I)

# Number words, so "nine eight seven six…" / "nau aath saat…" read as a phone number too.
_NUMBER_WORDS = {
    "zero": "0", "oh": "0", "one": "1", "two": "2", "three": "3", "four": "4", "five": "5", "six": "6",
    "seven": "7", "eight": "8", "nine": "9",
    "shunya": "0", "ek": "1", "do": "2", "teen": "3", "char": "4", "chaar": "4", "paanch": "5", "panch": "5",
    "chhe": "6", "chhah": "6", "che": "6", "saat": "7", "sat": "7", "aath": "8", "aat": "8", "nau": "9", "no": "9",
}
# A phone number with its digits split by dots, stars, slashes, emoji… ("98.765.432.10", "98*76*54*32*10").
_PHONE_LOOSE = re.compile(r"(?<!\d)(?:\+?\s?9\s?1[\s.\-_*/|:]{0,2})?[6-9](?:[\s.\-_*/|:~]{0,2}\d){9}(?!\d)")
# Before a domain ending people write with a space or a word in place of the dot: "google . com".
_STRONG_TLD = r"(?:com|net|org|io|xyz|ly|gg|info|biz|site|online|store|tk|ml|ga|cf|icu|top|shop|club)"

AI_BLOCK = ("harassment", "harassment/threatening", "hate", "hate/threatening", "sexual", "sexual/minors", "illicit")
AI_ALERT = ("self-harm", "self-harm/intent", "self-harm/instructions")

_rules_cache: tuple[float, dict] = (0.0, DEFAULT_RULES)


@dataclass
class Verdict:
    allowed: bool
    reasons: list[str] = field(default_factory=list)
    alert: bool = False          # deliver, but tell admins (self-harm)

    @property
    def message(self) -> str:
        if self.reasons == ["link_admin"]:
            return "Only admins can send links."
        if "competitor" in self.reasons:
            return "Promoting other coachings isn't allowed in this group."
        if "link" in self.reasons or "phone" in self.reasons or "invite" in self.reasons:
            return "Links, phone numbers and group invites aren't allowed here."
        return "This message goes against the group rules."


def rules() -> dict:
    """The built-in lists, plus what admins add in Firebase (chatConfig/moderation):
    extraWords / extraHindiWords / extraCompetitors are blocked too; allowWords un-blocks a
    built-in word that causes trouble (a name, a subject term)."""
    global _rules_cache
    at, cached = _rules_cache
    if time.time() - at < 60:
        return cached
    doc = db().settings.find_one({"_id": "moderation"}) or {}
    merged = {**DEFAULT_RULES, **{k: v for k, v in doc.items() if k != "_id"}}
    try:
        from . import chatconfig
        fb = chatconfig.get().get("moderation") or {}
    except Exception:  # noqa: BLE001
        fb = {}
    def words(v) -> list[str]:
        # A list, or what the Firebase console makes of one ({"0": "word", "1": "word"}).
        items = list(v.values()) if isinstance(v, dict) else (v if isinstance(v, list) else [])
        return [str(w).strip() for w in items if w is not None and str(w).strip()]
    allow = {w.lower() for w in words(fb.get("allowWords"))}
    merged["bannedWords"] = [w for w in list(merged.get("bannedWords", [])) + words(fb.get("extraWords")) if w.lower() not in allow]
    merged["bannedWordsHindi"] = [w for w in list(merged.get("bannedWordsHindi", [])) + words(fb.get("extraHindiWords")) if w not in allow]
    merged["competitors"] = list(merged.get("competitors", [])) + words(fb.get("extraCompetitors"))
    merged["bannedEmojis"] = list(merged.get("bannedEmojis", [])) + words(fb.get("extraEmojis"))
    # chatConfig/moderation/links: "everyone" (default) or "admins" (only group admins may send links).
    merged["linksFor"] = "admins" if str(fb.get("links", "everyone")).strip().lower() == "admins" else "everyone"
    _rules_cache = (time.time(), merged)
    return merged


def _deva(text: str) -> str:
    """Devanagari compared as written: the dot under letters (ड़ / ड़) and ँ / ं don't matter."""
    t = unicodedata.normalize("NFKD", text)
    t = t.replace("\u093c", "").replace("\u0901", "\u0902").replace("\u200d", "").replace("\u200c", "")
    return re.sub(r"\s+", " ", t)


_MASK = "*#%^&_~"


def _masked_hit(text: str, terms: list[str]) -> bool:
    """"f*ck", "ch#tiya", "b**ch": a word with a few letters hidden behind symbols still counts."""
    singles = [normalize(t) for t in terms if " " not in t.strip()]
    singles = [t for t in singles if len(t) >= 4]
    for token in re.findall(r"[a-z0-9@$!" + re.escape(_MASK) + r"]{4,}", _fold(text)):
        letters = sum(ch.isalpha() for ch in token)
        if letters < 2:
            continue
        # "c___hu__tiya": each run of symbols hides up to 2 letters (or none), at most 3 runs.
        parts = re.split("([" + re.escape(_MASK) + "]+)", token.translate(_LEET))
        runs = [x for x in parts if x and x[0] in _MASK]
        if not runs or len(runs) > 3:
            continue
        pattern = "".join("[a-z]{0,2}" if (x and x[0] in _MASK) else re.escape(x) for x in parts)
        if any(re.fullmatch(pattern, t) for t in singles):
            return True
    return False


def _fold(text: str) -> str:
    """Plain lowercase Latin: fancy fonts, full-width and circled letters (NFKC), look-alike letters
    from other alphabets, accents, and invisible characters (zero-width spaces, soft hyphens) off.
    Devanagari is dropped here; it has its own check."""
    t = unicodedata.normalize("NFKC", text or "").translate(_CONFUSABLE)
    return unicodedata.normalize("NFKD", t).encode("ascii", "ignore").decode().lower()


def normalize(text: str) -> str:
    t = _fold(text)
    t = t.translate(_LEET)
    t = re.sub(r"(.)\1{2,}", r"\1\1", t)          # "fuuuuck" -> "fuuck"
    t = re.sub(r"[^a-z0-9'\s]", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def _collapse(t: str) -> str:
    """Every repeated letter once: "fuuuck" and "fuck" compare equal."""
    return re.sub(r"(.)\1+", r"\1", t)


def _skeleton(t: str) -> str:
    """Consonants only, h dropped, repeats once: "madarchod", "maderchod", "mdrchd" are all "mdrcd"."""
    return _collapse("".join(ch for ch in t if ch.isalpha() and ch not in _VOWELS and ch != "h"))


def _single_terms(terms: list[str], min_len: int) -> list[str]:
    out = []
    for t in terms:
        n = normalize(t)
        if n and " " not in n and len(n) >= min_len:
            out.append(n)
    return out


def _tricks_hit(tokens: list[str], terms: list[str]) -> bool:
    """What people do to a word to get it past a list, on whole words only (so "therapist" never
    reads as "rapist", "point g and h" never as a slur):
    - split into pieces: "fu ck", "madar chod", "chu tiya" (2-4 pieces of 2+ letters each);
    - vowels dropped: "mdrchd", "bhnchd", "fckng" (a word with at most one vowel whose consonants
      match a listed word of 6+ letters);
    - written backwards: "aytihc", "kcuf" (listed words of 4+ letters)."""
    singles = _single_terms(terms, 4)
    if not singles or not tokens:
        return False
    exact = set(singles) | {_collapse(t) for t in singles}
    skeletons = {_skeleton(t) for t in singles if len(t) >= 6 and len(_skeleton(t)) >= 4}
    for i, tok in enumerate(tokens):
        word = re.sub(r"[^a-z]", "", tok)
        if len(word) >= 4:
            if word[::-1] in exact or _collapse(word[::-1]) in exact:
                return True
            if sum(ch in _VOWELS for ch in word) <= 1 and _skeleton(word) in skeletons:
                return True
        pieces = []
        for nxt in tokens[i:i + 4]:
            piece = re.sub(r"[^a-z]", "", nxt)
            if len(piece) < 2:
                break
            pieces.append(piece)
            if len(pieces) >= 2:
                joined = "".join(pieces)
                if joined in exact or _collapse(joined) in exact:
                    return True
                if sum(ch in _VOWELS for ch in joined) <= 1 and _skeleton(joined) in skeletons:
                    return True
    return False


def _link_view(text: str) -> str:
    """The text with written-out dots put back: "google dot com", "google (dot) com", "google . com",
    "g o o g l e . c o m", "t . me / abc", "insta [.] com" all read as an address."""
    t = _fold((text or "").replace("\u3002", ".").replace("\uff0e", ".").replace("\uff61", ".").replace("\u00b7", "."))
    t = re.sub(r"\s*[(\[{<]\s*(?:dot|\.)\s*[)\]}>]\s*", ".", t)
    t = re.sub(r"\s+(?:dot|d0t|daat|point)\s+", ".", t)
    t = re.sub(r"\s*[(\[{<]\s*(?:slash|/)\s*[)\]}>]\s*|\s+slash\s+", "/", t)
    t = re.sub(r"\b(\w) (?=\w\b)", r"\1", t)                       # "g o o g l e" -> "google"
    t = re.sub(r"(?<=[a-z])\s*\.\s*(?=" + _STRONG_TLD + r"\b)", ".", t)  # "google . com" -> "google.com"
    t = re.sub(r"\b(wa|t|www)\s*\.\s*(?=me\b|[a-z0-9-]+\.)", r"\1.", t)  # "wa . me", "www . site.in"
    t = re.sub(r"(\.(?:me|com|in|ly|gg))\s*/\s*", r"\1/", t)            # "t.me / abc"
    return t


def _url_hit(text: str) -> bool:
    return bool(_URL.search(text or "") or _URL.search(_link_view(text)))


def _invite_hit(text: str, norm: str, squeezed: str) -> bool:
    lv = _link_view(text)
    if _INVITE_LINK.search(text) or _INVITE_LINK.search(lv):
        return True
    if _INVITE.search(text) or _INVITE_LOOSE.search(norm) or _INVITE_LOOSE.search(squeezed):
        return True
    # "@rahul_09 on insta", "insta: @rahul_09"
    return bool(_HANDLE.search(_fold(text)) and (_APP_WORD.search(norm) or _APP_WORD.search(squeezed)))


def _phone_hit(text: str) -> bool:
    if _PHONE.search(text):
        return True
    folded = _fold(text)
    if _PHONE_LOOSE.search(folded):
        return True
    # Spelt out: ten number words in a row ("nine eight seven …", "nau aath saat …").
    words = re.findall(r"[a-z]+|\d", folded)
    digits = "".join(_NUMBER_WORDS.get(w, w if w.isdigit() else " ") for w in words)
    return bool(re.search(r"[6-9]\d{9}", digits.replace(" ", "|")))


def _has_term(norm: str, squeezed: str, term: str) -> bool:
    term_n = normalize(term)
    if not term_n:
        return False
    if " " in term_n:
        return term_n in norm or _collapse(term_n) in _collapse(norm)
    if re.search(rf"\b{re.escape(term_n)}\b", norm):
        return True
    # Stretched spellings, only for words of 4+ letters: short ones ("bc", "mc") must match exactly,
    # or "bcc" (a crystal lattice) would read as "bc".
    if len(term_n) >= 4 and re.search(rf"\b{re.escape(_collapse(term_n))}\b", _collapse(norm)):
        return True
    # "f u c k" / "f.u.c.k": letters spread out with spaces
    return len(term_n) >= 4 and re.search(rf"\b{re.escape(_collapse(term_n))}\b", _collapse(squeezed)) is not None


_EMOJI_MODS = re.compile("[\U0001F3FB-\U0001F3FF\uFE0E\uFE0F\u200D]")


def _plain_emoji(text: str) -> str:
    """Skin tones and joiners off: "🖕🏽" is "🖕"."""
    return _EMOJI_MODS.sub("", text or "")


def emoji_hit(text: str, *, reaction: bool = False) -> bool:
    """Explicit emoji. 💀, 😂, 🍑 alone are fine; 🖕 never; 🍆💦, 🍑😏, 👉👌 are sexual.
    A reaction is one emoji on someone else's message, so a suggestive one alone counts there."""
    r = rules()
    t = _plain_emoji(text)
    if any(_plain_emoji(e) in t for e in r.get("bannedEmojis", []) if e):
        return True
    if "👉👌" in t or "👌👈" in t:
        return True
    suggestive = {e for e in (_plain_emoji(x) for x in r.get("suggestiveEmojis", [])) if e and e in t}
    if reaction:
        return bool(suggestive)
    faces = any(_plain_emoji(f) in t for f in r.get("suggestiveFaces", []) if f)
    return len(suggestive) >= 2 or (len(suggestive) == 1 and faces)


# Reasons that count as explicit (sexual / abusive). Only these mute a student; links, phone
# numbers, other coachings' names are stopped but never punished.
_EXPLICIT_AI = ("sexual", "abuse", "hate")


def is_explicit(reasons) -> bool:
    for r in reasons or []:
        r = str(r)
        if r in ("abusive", "emoji", "pdf_text:abusive", "pdf_text:emoji") or r.startswith("nudity:"):
            return True
        if r.startswith("ai:") and r[3:].split("/")[0] in _EXPLICIT_AI:
            return True
    return False


def has_link(text: str) -> bool:
    return _url_hit(text)


def check(text: str, *, is_staff: bool, ai: bool = True, can_link: Optional[bool] = None) -> Verdict:
    """[can_link]: links (a Meet link, a PDF on Drive…) are for admins only. None = the old rule
    (staff yes, students no)."""
    r = rules()
    norm = normalize(text)
    squeezed = re.sub(r"\b(\w) (?=\w\b)", r"\1", norm)
    tokens = norm.split()
    reasons: list[str] = []

    deva = _deva(text)
    deva_tight = re.sub(r"[\s\u200b-\u200f\u2060\ufeff.*_\-]", "", deva)   # "म ा द र च ो द", "मा.दर.चो.द"
    banned = r.get("bannedWords", [])
    if any(_has_term(norm, squeezed, w) for w in banned) \
            or any(_deva(w) in deva for w in r.get("bannedWordsHindi", []) if w) \
            or any(len(t) >= 4 and t in deva_tight for t in (_deva(w).replace(" ", "") for w in r.get("bannedWordsHindi", []) if w)) \
            or _masked_hit(text, banned) \
            or _tricks_hit(tokens, banned):
        reasons.append("abusive")
    if emoji_hit(text):
        reasons.append("emoji")
    admins_only = r.get("linksFor", "everyone") == "admins"
    if admins_only and is_staff and can_link is False and _url_hit(text):
        reasons.append("link_admin")                   # a teacher who isn't an admin
    if not is_staff:
        competitors = r.get("competitors", [])
        if any(_has_term(norm, squeezed, c) for c in competitors) or _tricks_hit(tokens, competitors):
            reasons.append("competitor")
        if admins_only and r.get("blockLinksForStudents", True) and _url_hit(text):
            reasons.append("link")
        if _invite_hit(text, norm, squeezed):
            reasons.append("invite")
        if r.get("blockPhonesForStudents", True) and _phone_hit(text):
            reasons.append("phone")

    # Self-harm is never blocked: the message goes through and the group's admins are told.
    alert = any((p in norm) if p.isascii() else (_deva(p) in deva) for p in r.get("selfHarmPhrases", []))
    if not reasons and ai and r.get("useAiModeration", True):
        ai = _ai_categories(text)
        if ai:
            blocked = [c for c in AI_BLOCK if ai.get(c)]
            if blocked:
                reasons.extend(f"ai:{c}" for c in blocked)
            alert = alert or any(ai.get(c) for c in AI_ALERT)

    return Verdict(allowed=not reasons, reasons=reasons, alert=alert)


def _ai_categories(text: str) -> Optional[dict]:
    if not settings.OPENAI_API_KEY:
        return None
    try:
        resp = requests.post(
            "https://api.openai.com/v1/moderations",
            headers={"Authorization": f"Bearer {settings.OPENAI_API_KEY}"},
            json={"model": "omni-moderation-latest", "input": text[:4000]},
            timeout=2.5,
        )
        if resp.status_code != 200:
            return None
        result = (resp.json().get("results") or [{}])[0]
        return result.get("categories") or {}
    except Exception:  # noqa: BLE001  (network, bad JSON…): the message simply isn't AI-checked
        return None


def ai_check(text: str) -> Verdict:
    """Only the AI part (run after a message is delivered, so sending never waits for it)."""
    if not text or not rules().get("useAiModeration", True):
        return Verdict(allowed=True)
    found = _ai_categories(text)
    if not found:
        return Verdict(allowed=True)
    blocked = [f"ai:{c}" for c in AI_BLOCK if found.get(c)]
    return Verdict(allowed=not blocked, reasons=blocked, alert=any(found.get(c) for c in AI_ALERT))

