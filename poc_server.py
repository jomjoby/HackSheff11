import contextlib
import hashlib
import json
import os
import queue
import random
import re
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

LLM_URL = "http://127.0.0.1:8080/v1/chat/completions"

# Speech-to-text lives in stt.py (needs `pip install faster-whisper`).
# Everything else still works without it.
try:
    import stt
except ImportError:
    stt = None
MAX_AUDIO_BYTES = 20 * 1024 * 1024
LAST_RECORDING = os.path.join(os.path.dirname(os.path.abspath(__file__)), "last_recording.webm")


def log(msg):
    """Print to the poc_server window straight away."""
    print(time.strftime("%H:%M:%S"), msg, flush=True)


# ---- LED face on the UNO Q (optional) ----
# led_helper.py runs on the board on port 8090; we reach it through `adb forward tcp:8090 tcp:8090`.
# If the link isn't there, every LED call quietly does nothing.
LED_URL = os.environ.get("LED_URL", "http://127.0.0.1:8090")
ADB = os.environ.get("ADB", os.path.expandvars(
    r"%LOCALAPPDATA%\AppLab\a15\data\packages\arduino\tools\adb\32.0.0\adb.exe"))
HEALTH_URL = LLM_URL.split("/v1/")[0] + "/health"
LED_STATES = ["idle", "listening", "thinking", "speaking", "marking", "offline"]
_led_queue = queue.Queue()
_llm_online = None  # None = not checked yet


def led(state, why=""):
    """Queue a face state. 'idle' shows 'offline' instead while llama-server is down."""
    if state == "idle" and _llm_online is False:
        state, why = "offline", f"{why}; llama-server is down".lstrip("; ")
    log(f"[led] {state:<9} <- {why or 'server'}")
    _led_queue.put(state)


def send_led(state):
    """Send one state to led_helper.py on the board. Returns (ok, detail)."""
    try:
        with urllib.request.urlopen(f"{LED_URL}/{state}", timeout=2) as resp:
            return True, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return False, exc.read().decode("utf-8", "replace")
    except Exception as exc:
        return False, f"LED helper not reachable at {LED_URL} ({exc})"


_led_last_error = None


def _led_worker():
    global _led_last_error
    while True:
        state = _led_queue.get()
        while not _led_queue.empty():          # only the latest state matters
            state = _led_queue.get_nowait()
        ok, detail = send_led(state)
        if ok:
            _led_last_error = None
        elif detail != _led_last_error:        # say why once, not on every state
            _led_last_error = detail
            log(f"[led] not shown on the board: {detail}")


def _watch_llm():
    """Show 'offline' on the face while llama-server can't be reached.
    A busy board can answer slowly, so wait 10 s and need two failures in a row."""
    global _llm_online
    failures = 0
    while True:
        try:
            urllib.request.urlopen(HEALTH_URL, timeout=10).close()
            failures = 0
        except urllib.error.HTTPError:
            failures = 0                       # it answered, so it's reachable
        except Exception:
            failures += 1
        online = failures < 2
        if online != _llm_online:
            _llm_online = online
            led("idle", "llama-server is back" if online else "health check")
        if online and _model_name is None:
            _find_model_name()
        time.sleep(5)


_model_name = None          # e.g. "llama-3.2-3b-instruct-q4_k_m", for the page's status line


def _find_model_name():
    global _model_name
    try:
        url = LLM_URL.split("/v1/")[0] + "/v1/models"
        with urllib.request.urlopen(url, timeout=5) as resp:
            first = json.loads(resp.read())["data"][0]["id"]
        _model_name = os.path.splitext(os.path.basename(first.replace("\\", "/")))[0]
    except Exception:
        pass


def board_status():
    """Board / Model / Voice for the status line on the page."""
    try:                                       # led_helper.py answers on the board if it's running
        urllib.request.urlopen(f"{LED_URL}/", timeout=1).close()
        board = True
    except Exception:
        board = False
    return {
        "board": board,
        "model_online": bool(_llm_online),
        "model": _model_name,
        "voice": "ElevenLabs" if ELEVEN_KEY else "browser voice",
    }


def start_led():
    try:   # make the board's port 8090 reachable from this laptop
        subprocess.run([ADB, "forward", "tcp:8090", "tcp:8090"], capture_output=True, timeout=5)
    except Exception:
        pass
    threading.Thread(target=_led_worker, daemon=True).start()
    threading.Thread(target=_watch_llm, daemon=True).start()


def preload_stt():
    """Load Whisper at startup so the first Record click is fast."""
    if stt is None:
        print("Speech-to-text off: run  pip install faster-whisper  to enable it")
        return
    try:
        stt._get_model()
        print("Speech-to-text ready (stt.py)")
    except Exception as exc:
        print(f"Speech-to-text failed to load: {exc}")

# llama-server runs with -c 2048, so keep inputs small.
MAX_REFERENCE_CHARS = 2500    # longer references are trimmed
MAX_EXPLANATION_CHARS = 2500  # longer explanations are rejected


# ---------- Load a file into the Reference box (extraction code is in notes.py) ----------
import notes as _notes                         # extract_text / pick_relevant (standard library only)

UPLOAD_TYPES = (".pptx", ".docx", ".pdf", ".txt", ".md")
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
MARKER_RE = re.compile(r"^--- (Slide|Page) \d+ ---$", re.MULTILINE)


def _top_words(text, n=40):
    """The note's most frequent content words: what the whole file is mostly about."""
    counts = {}
    for w in re.findall(r"[a-z]+", text.lower()):
        if len(w) > 3 and w not in STOPWORDS and w not in GENERIC_WORDS:
            counts[w] = counts.get(w, 0) + 1
    return " ".join(sorted(counts, key=counts.get, reverse=True)[:n])


def _chunks(text):
    return [c.strip() for c in re.split(r"\n\s*\n|(?=--- (?:Slide|Page) \d+ ---)", text) if c and c.strip()]


def trim_long_notes(text, explanation=""):
    """Long file (e.g. 30+ slides) -> the most relevant slides/pages, about MAX_REFERENCE_CHARS long.
    1. Lines repeated on 3+ slides (footers, reminders, the lecture title) are boilerplate: dropped.
    2. Slides are ranked by pick_relevant() (notes.py) against the explanation if one is typed already,
       otherwise against the file's own most frequent words; slides that match nothing are left out."""
    chunks = _chunks(text)
    seen = {}
    for c in chunks:
        for line in {l.strip().lower() for l in c.splitlines() if l.strip() and not MARKER_RE.match(l.strip())}:
            seen[line] = seen.get(line, 0) + 1
    repeated = {l for l, n in seen.items() if n >= 3}
    cleaned, used = [], set()
    for c in chunks:
        lines = []
        for l in c.splitlines():
            key = l.strip().lower()
            if key in repeated:
                if key in used:
                    continue                   # repeated line: keep only its first copy
                used.add(key)
            lines.append(l)
        # keep slides with at least one sentence long enough to be a key point (not just a title)
        if any(len(re.findall(r"[a-z0-9']+", l.lower())) >= MIN_POINT_WORDS
               for l in lines if not MARKER_RE.match(l.strip())):
            cleaned.append("\n".join(lines))
    cleaned = cleaned or chunks
    target = explanation.strip() or _top_words("\n".join(cleaned))
    matching = [c for c in cleaned if _notes._words(c) & _notes._words(target)] or cleaned
    return _notes.pick_relevant("\n\n".join(matching), target, MAX_REFERENCE_CHARS)


def extract_reference(filename, raw, explanation=""):
    """Uploaded file -> (text for the Reference box, info). Raises ValueError with a clear message."""
    name = filename.lower()
    if not name.endswith(UPLOAD_TYPES):
        ext = os.path.splitext(name)[1]
        what = f"{ext} files" if ext else "files with no extension"
        raise ValueError(f"Can't read {what}. Use .pptx, .docx, .pdf, .txt or .md.")
    if not raw:
        raise ValueError(f"{filename} is empty.")
    if name.endswith(".pdf"):
        try:
            import pypdf  # noqa: F401
        except ImportError:
            raise ValueError("Reading PDFs needs pypdf. Run:  pip install pypdf  then restart poc_server.py "
                             "(or paste the text in instead).")
    try:
        text = _notes.extract_text(filename, raw).strip()
    except ValueError:
        raise
    except Exception as exc:
        log(f"[file] could not read {filename}: {exc!r}")
        raise ValueError(f"Couldn't read {filename}. Is it a real {os.path.splitext(name)[1]} file?")
    if not text:
        if name.endswith(".pdf"):
            raise ValueError(f"No text found in {filename}. It looks like a scanned PDF (pictures of pages), "
                             "which can't be read. Paste the text in instead.")
        raise ValueError(f"No text found in {filename}.")

    unit = "slides" if name.endswith(".pptx") else "pages" if name.endswith(".pdf") else ""
    total = len(MARKER_RE.findall(text))
    full = len(text)
    if full > MAX_REFERENCE_CHARS:
        text = trim_long_notes(text, explanation)
    kept = len(MARKER_RE.findall(text))
    text = MARKER_RE.sub("", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()[:MAX_REFERENCE_CHARS]
    if total == 1:
        unit = unit[:-1]                       # "1 slide", "1 page"
    return text, {"filename": filename, "count": total, "unit": unit, "kept": kept,
                  "trimmed": full > MAX_REFERENCE_CHARS, "chars": len(text)}


def load_env(path=".env"):
    """Minimal .env loader (no extra packages needed)."""
    if not os.path.exists(path):
        return
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env()
ELEVEN_KEY = os.environ.get("API_KEY", "")
ELEVEN_VOICE = os.environ.get("ELEVENLABS_VOICE_ID", "fATgBRI8wg5KkDFg8vBd")  # default voice
ELEVEN_MODEL = os.environ.get("ELEVENLABS_MODEL_ID", "eleven_flash_v2_5")  # low latency

MAX_POINTS = 12
# Bullets: "-", "*", "•", "1.", "2)", "3 -", plus symbol-font bullets that come through as a
# letter or sign when pasting from PowerPoint / Word / PDF: "pRainforests ...", "l The ...", "§ ...".
BULLET_RE = re.compile(r"^\s*(?:[-*••▪►➢✓§Ø·üŸ¨]+"
                       r"|[lnopquvw]\s*(?=[A-Z][a-z])|\(?\d+[.):]|\d+\s*-)\s*")
NONE_WORDS = {"", "none", "no", "nothing", "n/a", "na", "-"}
NONE_RE = re.compile(r"^(none|nothing|n/?a|nil)\b(?![,:;]|\s+(of|but)\b)|^no (mistakes?|errors?|contradictions?)\b"
                     r"|^(there are|there were|i found) no\b", re.IGNORECASE)


def is_none(text):
    """True for 'None', 'None.', 'None found', 'No mistakes.', 'N/A', '**None**' and the like."""
    t = (text or "").strip().strip("*_`\"'").strip().rstrip(".!")
    return t.lower() in NONE_WORDS or bool(NONE_RE.match(t))

EXAMPLE = (
    "Example:\n"
    "Points:\n"
    "1. Plants need sunlight.\n"
    "2. Chlorophyll is green.\n"
    "3. Photosynthesis makes glucose.\n"
    "Student Explanation: Leaves catch light from the sun and turn it into sugar for food, "
    "and chlorophyll is red.\n"
    "Reply:\n"
    "Covered: 1, 3\n"
    "Mistake: student said chlorophyll is red | correct: chlorophyll is green\n"
    "\n"
    "Example:\n"
    "Points:\n"
    "1. Deserts get less than 250 mm of rain a year.\n"
    "2. The Sahara is a hot desert in North Africa.\n"
    "Student Explanation: Deserts are places where it rains a lot, like the Sahara in South America.\n"
    "Reply:\n"
    "Covered: None\n"
    "Mistake: student said the Sahara is in South America | correct: the Sahara is in North Africa\n"
)


def split_points(reference):
    """Turn the reference note into a list of up to MAX_POINTS key points."""
    lines = [BULLET_RE.sub("", line).strip() for line in reference.splitlines()]
    points = [line for line in lines if line]
    if len(points) == 1:
        # One long paragraph: split it into sentences instead.
        points = [s.strip() for s in re.split(r"(?<=[.!?])\s+", points[0]) if s.strip()]
    return points[:MAX_POINTS]


STOPWORDS = set("""
a an the and or but if then so as of in on at to for from by with into onto over under
up down out off about than that this these those there here it its they them their
he she his her we our you your i me my is are was were be been being am do does did
has have had can could will would should may might must not no nor very more most
also just only such which who whom what when where why how all any each both some
s t""".split())
# Generic words: they appear in right AND wrong explanations ("found mostly near the North Pole"),
# so they never count as evidence in the safety nets. (Size words like large/small are NOT
# generic: they tell "large intestine" from "small intestine".)
GENERIC_WORDS = set("""
found find near nearby close mostly mainly usually often lots lot very many much
less every around about called known type types kind kinds part parts thing things way ways
place places area areas really quite get gets got lives living
""".split())
KEYWORD_PREFIX = 5         # after -s/-ed/-ing: cooled / cools -> "cool", stress != strength
RESCUE_MATCH = 0.6         # missed point -> covered if at least this share of key words match
REJECT_MATCH = 0.2         # covered point -> missed if this share or less match


def _stem(word):
    for suffix in ("ing", "ed"):
        if word.endswith(suffix) and len(word) - len(suffix) >= 3:
            return word[:-len(suffix)]
    if word.endswith("s") and not word.endswith("ss") and len(word) > 3:
        return word[:-1]
    return word


# Words that mean the same thing for the word safety nets (first word of each group is used).
SYNONYM_GROUPS = [
    ["sun", "sunlight", "sunshine", "light", "solar"],
    ["air", "atmosphere"],
    ["ground", "surface", "land", "soil"],
    ["heat", "warm", "warmth", "hot", "thermal"],
    ["cool", "cold"],
    ["water", "liquid"],
    ["earth", "planet", "world"],
    ["life", "live", "living", "alive"],
    ["big", "large", "huge"],
    ["small", "tiny", "little"],
    ["make", "produce", "create"],
    ["break", "split"],
    ["travel", "pass", "move", "come", "flow"],
    ["release", "emit", "radiate"],
    ["rain", "rainfall", "rainy", "rainwater"],
    ["forest", "jungle", "woodland"],
    ["dense", "thick"],
    ["wildlife", "animal", "creature"],
]


def _stem5(word):
    return _stem(word)[:KEYWORD_PREFIX]


# Matched on whole words (and their -s/-ed/-ing form) BEFORE cutting to 5 letters, so
# "rainfall" -> rain but "rainforest" stays "rainf".
SYNONYM_WORDS = {}
for _group in SYNONYM_GROUPS:
    for _w in _group:
        SYNONYM_WORDS[_w] = SYNONYM_WORDS[_stem(_w)] = _stem5(_group[0])


def word_key(word):
    """One word -> its matching key: synonym group, else the 5-letter stem."""
    return SYNONYM_WORDS.get(word) or SYNONYM_WORDS.get(_stem(word)) or _stem5(word)


def _is_key_word(w, min_len=3):
    return len(w) >= min_len and w not in STOPWORDS and w not in GENERIC_WORDS


def key_stems(text):
    """Key words of a text, cut to their first few letters (stopwords and generic words
    dropped, synonyms merged)."""
    words = re.findall(r"[a-z]+", text.lower())
    return {word_key(w) for w in words if _is_key_word(w)}


def topic_stems(points):
    """The topic itself (e.g. 'rainforest', and 'forest' inside it): words in more than half
    the points, plus words contained in those. Saying them doesn't show a point was covered."""
    if len(points) < 3:
        return set()
    counts = {}
    for point in points:
        for stem in key_stems(point):
            counts[stem] = counts.get(stem, 0) + 1
    topic = {stem for stem, n in counts.items() if n > len(points) / 2}
    words = {_stem(w) for p in points for w in re.findall(r"[a-z]+", p.lower()) if _is_key_word(w)}
    topic_words = {w for w in words if word_key(w) in topic}
    topic |= {word_key(w) for w in words if len(w) >= 4
              and any(w != t and w in t for t in topic_words)}       # forest in rainforest
    return topic


def keyword_check(points, covered, explanation):
    """Safety nets on the model's answer, using key words shared with the explanation:
    - rescue: a point marked missed counts as covered if >= 60% of its key words match,
      or if one of its distinctive 5+ letter words (equator, rainfall) is in the explanation
    - reject: a point marked covered moves to missed if <= 20% match,
      or if none of its DISTINCTIVE key words (not in any other point) are in the explanation
      and its overall match is under 60%
    Generic words (found, near, mostly...) and the topic word (rainforest/forest) never count."""
    said = key_stems(explanation)
    topic = topic_stems(points)
    all_keys = [key_stems(p) - topic for p in points]
    result = []
    for i, point in enumerate(points, 1):
        keys = all_keys[i - 1]
        others = set().union(*(k for j, k in enumerate(all_keys, 1) if j != i))
        if i in covered:
            distinctive = keys - others        # e.g. large / water / waste, not intestine
            overall = len(keys & said) / len(keys) if keys else 0
            if distinctive and not (distinctive & said) and overall < RESCUE_MATCH:
                continue                       # its own ideas never came up
            if not keys or overall > REJECT_MATCH:
                result.append(i)
        elif keys and len(keys & said) / len(keys) >= RESCUE_MATCH:
            result.append(i)
        else:
            # A specific word that only this point uses (5+ letters: equator, rainfall) is strong evidence.
            hits = (long_stems(point) - others - topic) & said
            if hits:
                log(f"[mark] point {i} rescued by its distinctive word(s) {sorted(hits)}")
                result.append(i)
    return result


def long_stems(text):
    """Like key_stems, but only from words of 5+ letters."""
    words = re.findall(r"[a-z]+", text.lower())
    return {word_key(w) for w in words if _is_key_word(w, 5)}


# ---- Yes/no check on covered points whose most specific word never came up ----
# Common verbs are never "the specific word" of a point (they appear in right AND wrong answers).
COMMON_VERBS = {word_key(w) for w in """
release released releases absorb absorbed absorbs take taken takes took make makes made need needs
needed enter enters entered find found use uses used produce produces produced contain contains
help helps cause causes allow allows become becomes called include includes provide provides
give gives given turn turns turned happen happens keep keeps form forms formed
""".split()}
# Never the specific word either: linking words and everyday describing words.
FILLER_WORDS = set("""
through their there which where while about above after again against along among around before
below between beyond during except inside instead other others since under until upon within
without would could should might every heavy strong quick quickly close closely great certain
""".split())
MAX_VERIFY_CHECKS = 2


def pronoun_candidates(points, i):
    """Sentences a leading It/They in point i may refer to: the topic (point 1), then the
    earlier points, nearest first."""
    return points[:1] + [points[j] for j in range(i - 2, 0, -1)] if i > 1 else []


def specific_word(points, i, topic=frozenset()):
    """Point i's most specific word: the first word (5+ letters) that appears in no other point,
    isn't the topic and isn't a common verb. "Oxygen is released into the air" -> "oxygen"."""
    others = set().union(*(key_stems(p) for j, p in enumerate(points, 1) if j != i))
    for w in re.findall(r"[a-z]+", points[i - 1].lower()):
        key = word_key(w)
        if (_is_key_word(w, 5) and key not in others and key not in topic and key not in COMMON_VERBS
                and w not in FILLER_WORDS and not w.endswith(("ed", "ing", "ly", "els", "ses"))):
            return w
    return None


def verify_prompt(explanation, point, prev_points):
    # The explanation comes first, so llama-server can reuse it from its cache for the 2nd check.
    return (f"Explanation: {explanation}\n\n"
            f"Does the explanation say that {as_that_clause(point, prev_points)}? "
            f"Answer yes if it says the same idea, even in different words or with less detail. "
            f"Answer no only if it leaves it out or says something different. Answer only yes or no.")


def verify_covered(points, covered, explanation, ask):
    """For covered points whose specific word is NOT in the explanation, ask the model yes/no
    (at most MAX_VERIFY_CHECKS). A "no" moves the point to missed. If the explanation still talks
    about the same thing (shares at least half of the point's other key words), it's a contradiction:
    returns that point as the mistake. Returns (covered, mistake_point or None)."""
    said = key_stems(explanation)
    topic = topic_stems(points)
    covered, mistake, checks = list(covered), None, 0
    for i in list(covered):
        word = specific_word(points, i, topic)
        if not word or word_key(word) in said:
            continue
        if checks == MAX_VERIFY_CHECKS:
            log(f"[verify] point {i}: '{word}' not said, but already did {checks} checks")
            break
        checks += 1
        try:
            reply = ask(verify_prompt(explanation, points[i - 1], pronoun_candidates(points, i)))
        except Exception as exc:
            log(f"[verify] point {i}: check failed ({exc}), kept as covered")
            continue
        answer = reply.strip().strip("*.\"' ").lower()
        log(f"[verify] point {i}: '{word}' not in the explanation -> asked, model said {answer[:20]!r}")
        if not answer.startswith("no"):
            continue
        covered.remove(i)
        rest = key_stems(points[i - 1]) - topic - {word_key(word)}
        if mistake is None and rest and len(rest & said) * 2 >= len(rest):
            # Only a contradiction if one student sentence is really ABOUT this point (at least 40% of its
            # key words are in the point); sharing a couple of everyday words (see, sun) is not enough.
            sentence = student_sentence_about(points, i, explanation) or ""
            s_keys = key_stems(sentence) - topic
            point_keys = key_stems(points[i - 1]) - topic
            if s_keys and len(s_keys & point_keys) >= ABOUT_POINT_SHARE * len(s_keys):
                mistake = i
                log(f"[verify] point {i}: the explanation says something different about it -> mistake")
            else:
                log(f"[verify] point {i}: just not mentioned (no student sentence is about it) -> missed, no mistake")
    return covered, mistake


ABOUT_POINT_SHARE = 0.4


MAX_KEY_POINTS = 10
KEY_POINTS_CACHE = {}      # sha256 of the FULL note text -> (points, groups)
MIN_POINT_WORDS = 4        # sentences shorter than this are dropped


# "<Topic> describes / refers to / is about / is the study of ..." only says what the topic is.
INTRO_RE = re.compile(
    r"^\s*(?:\w+[\s'-]+){0,5}?(?:describes|refers to|is about|are about|explains|looks at|covers|"
    r"is the (?:study|name|term|word) (?:of|for|given to)|is a (?:term|name|word) (?:for|given to)|"
    r"is (?:a|an|the) (?:topic|subject) (?:of|about|that))\b", re.IGNORECASE)
# Words that still make it a real fact even after an intro verb ("... explains why rain falls" is not).
INTRO_ONLY_WORDS = {"how", "what", "the", "a", "an", "way", "ways", "process", "processes", "around", "about",
                    "earth", "world", "planet", "it", "things", "something", "topic", "idea", "ideas", "in", "of"}


def is_intro_sentence(sentence):
    """True for a sentence that only introduces the topic, e.g. "The water cycle describes how water
    moves around the Earth." Not for one with a real fact or step ("Photosynthesis is how plants
    make glucose from carbon dioxide and water" is kept: it doesn't use an intro verb)."""
    m = INTRO_RE.match(sentence)
    if not m:
        return False
    subject = {w.lower() for w in re.findall(r"[A-Za-z]+", sentence[:m.start()] + sentence[:m.end()])}
    rest = [w.lower() for w in re.findall(r"[A-Za-z]+", sentence[m.end():])]
    # What's left after the intro verb: drop filler and the topic's own words ("water" in "the water cycle").
    content = [w for w in rest if w not in INTRO_ONLY_WORDS and w not in STOPWORDS and w not in GENERIC_WORDS
               and _stem(w) not in {_stem(s) for s in subject} and w not in {"move", "moves", "moving", "works",
                                                                               "work", "happens", "happen"}]
    return len(content) <= 1


def make_key_points(text):
    """Instant, no AI: reference text -> up to 10 distinct key points to mark against.
    Returns (points, groups): points split from one sentence share a group (shown as 3a / 3b)."""
    points, groups, seen = [], [], set()
    group = 0
    for line in text.splitlines():
        line = BULLET_RE.sub("", line).strip()
        for whole in re.split(r"(?<=[.!?])\s+", line):
            parts = []
            for sentence in split_ideas(whole.strip()):
                words = re.findall(r"[a-z0-9']+", sentence.lower())
                key = " ".join(words)
                if len(words) < MIN_POINT_WORDS or key in seen:
                    continue                   # too short, or a duplicate (ignoring case and punctuation)
                if is_intro_sentence(sentence):
                    log(f"[points] skipped intro sentence: {sentence!r}")
                    continue                   # only says what the topic is, no fact to mark
                seen.add(key)
                parts.append(sentence)
            if not parts:
                continue
            group += 1
            for sentence in parts:
                if len(points) == MAX_KEY_POINTS:
                    return points, groups
                points.append(sentence)
                groups.append(group)
    return points, groups


NUMBERED_RE = re.compile(r"\s*(\d+)\s*([a-z])?\s*[.):]\s+(\S.*)")


def is_numbered_list(text):
    """True if the note is already a numbered list (most lines start with "1." / "2)" / "3a.")."""
    lines = [l for l in text.splitlines() if l.strip()]
    numbered = [l for l in lines if NUMBERED_RE.match(l)]
    return len(numbered) >= 2 and len(numbered) >= 0.8 * len(lines)


def parse_points(text):
    """Key points box / numbered note -> (points, groups). "3a." and "3b." share group 3,
    so a sentence split into two ideas still counts as one sentence's worth of marks."""
    if not is_numbered_list(text):
        points = split_points(text)
        return points, list(range(1, len(points) + 1))
    points, groups = [], []
    for line in text.splitlines():
        m = NUMBERED_RE.match(line)
        if m and len(points) < MAX_POINTS:
            points.append(m.group(3).strip())
            # a lettered line joins its number's group; a plain number is its own group
            groups.append(int(m.group(1)) if m.group(2) else f"{m.group(1)}#{len(points)}")
    return points, groups


def number_points(points, groups):
    """(points, groups) -> "1. ...\\n2a. ...\\n2b. ..." for the key points box."""
    sizes = {g: groups.count(g) for g in groups}
    seen, lines = {}, []
    for point, g in zip(points, groups):
        seen[g] = seen.get(g, 0) + 1
        n = len({x for x in groups[:groups.index(g) + 1]})
        letter = "abcdefghij"[seen[g] - 1] if sizes[g] > 1 else ""
        lines.append(f"{n}{letter}. {point}")
    return "\n".join(lines)


def split_ideas(sentence):
    """One idea per point: "The surface gives off heat, and gases trap some of it." ->
    two sentences. Splits at ", and" / ", but" / ";" only when both halves have 4+ words."""
    parts = [p.strip(" ,;.") for p in re.split(r",\s+(?:and|but)\s+|;\s*", sentence)]
    if len(parts) < 2 or any(len(p.split()) < MIN_POINT_WORDS for p in parts):
        return [sentence]
    end = sentence.rstrip()[-1] if sentence.rstrip()[-1:] in ".!?" else "."
    return [p[:1].upper() + p[1:] + end for p in parts]


def first_sentence(text):
    return re.split(r"(?<=[.!?])\s+", text.strip(), maxsplit=1)[0]


def parse_reply(text, n):
    """Read the Covered / Mistakes lines from the model's reply."""
    fields = {}
    for line in text.splitlines():
        m = re.match(r"\s*\**\s*(covered|mistakes?)\s*\**\s*:\s*(.*)", line, re.IGNORECASE)
        key = m and ("covered" if m.group(1).lower() == "covered" else "mistake")
        if m and key not in fields:
            fields[key] = m.group(2).strip().strip("*").strip()

    covered = sorted({int(x) for x in re.findall(r"\d+", fields.get("covered", "")) if 1 <= int(x) <= n})
    mistakes = fields.get("mistake", "").strip()
    if is_none(mistakes):
        mistakes = None
    return covered, mistakes


MISTAKE_RE = re.compile(r"^\s*(?:the\s+)?student\s+said\s*:?\s*(?P<said>.+?)\s*\|\s*correct\s*:?\s*(?P<right>.+?)\s*$",
                        re.IGNORECASE)


def check_model_mistake(mistake, explanation, points):
    """Model reply "student said <X> | correct: <Y>" -> "You said X, but it should be that Y", or None.
    Kept only if X really comes from the student: at least half of its key words (not the topic)
    are in the explanation. A bare sentence (e.g. a reference sentence on its own) is never used."""
    if not mistake:
        return None
    m = MISTAKE_RE.match(mistake)
    if not m:
        log(f"[mistake] dropped (not in the 'student said ... | correct: ...' format): {mistake!r}")
        return None
    said = m.group("said").strip().strip("\"'").rstrip(".!? ")
    right = m.group("right").strip().strip("\"'").rstrip(".!? ")
    keys = key_stems(said) - topic_stems(points)
    if not keys or not right or len(keys & key_stems(explanation)) * 2 < len(keys):
        log(f"[mistake] dropped: the student never said {said!r}")
        return None
    return you_said(said, right)


YOU_SAID_RE = re.compile(r"^You said (?P<said>.+?), but it should be that (?P<right>.+)$", re.DOTALL)


def mistake_is_shown(mistake, explanation, points):
    """Final gate for every mistake: only "You said <X>, but it should be that <Y>" where at least half
    of X's key words (not the topic) are in the student's explanation. Anything else - e.g. a bare
    reference sentence - is dropped (and so costs no marks)."""
    m = YOU_SAID_RE.match(mistake.strip())
    if not m:
        log(f"[mistake] dropped (not 'You said ..., but it should be that ...'): {mistake!r}")
        return False
    topic = topic_stems(points)
    said = key_stems(m.group("said")) - topic
    student = key_stems(explanation)
    if not said or len(said & student) * 2 < len(said):
        log(f"[mistake] dropped: the student never said {m.group('said')!r}")
        return False
    # A real mistake: the student said something that ISN'T in the right version (heats vs cools,
    # North Pole vs equator). "You said <the reference sentence>, but it should be <the same>" is fake.
    if not (said - key_stems(m.group("right"))) & student:
        log(f"[mistake] dropped: nothing in {m.group('said')!r} differs from the right version")
        return False
    return True


def you_said(said, right):
    """"You said X, but it should be that Y." (first letters lower-cased, no full stops)."""
    said = _lower_first(said.strip().rstrip(".!? "), KNOWN_NAMES)
    right = _lower_first(right.strip().rstrip(".!? "), KNOWN_NAMES)
    if not right.lower().startswith("that "):
        right = "that " + right
    return f"You said {said}, but it should be {right}"


# Opposite pairs for the contradiction check: (one side, other side), with their word forms.
OPPOSITES = [
    ("heat heats heated heating hot hotter warm warms warmed warming warmer",
     "cool cools cooled cooling cooler cold colder"),
    ("rise rises rising rose", "fall falls falling fell sink sinks sinking sank"),
    ("increase increases increased increasing", "decrease decreases decreased decreasing"),
    ("absorb absorbs absorbed absorbing", "release releases released releasing"),
    ("gain gains gained gaining", "lose loses lost losing"),
    ("more", "less fewer"),
    ("up", "down"),
    ("before", "after"),
    ("expand expands expanded expanding", "contract contracts contracted contracting"),
    ("inhale inhales inhaled inhaling", "exhale exhales exhaled exhaling"),
    ("positive", "negative"),
]
OPPOSITE_SIDE = {}
for _n, (_a, _b) in enumerate(OPPOSITES):
    for _w in _a.split():
        OPPOSITE_SIDE[_w] = (_n, 0)
    for _w in _b.split():
        OPPOSITE_SIDE[_w] = (_n, 1)
CONTRADICTION_MIN_SHARED = 2   # a student sentence must share this many key words with a point


def _sides(text):
    """{pair number: {sides used}} for the opposite words in a text."""
    found = {}
    for w in re.findall(r"[a-z]+", text.lower()):
        if w in OPPOSITE_SIDE:
            n, side = OPPOSITE_SIDE[w]
            found.setdefault(n, set()).add(side)
    return found


def student_sentence_about(points, i, explanation):
    """The student's sentence that best matches point i (shares the most key words), or None."""
    topic = topic_stems(points)
    keys = key_stems(points[i - 1]) - topic
    best, best_n = None, 0
    for sentence in re.split(r"(?<=[.!?])\s+|\n", explanation):
        n = len((key_stems(sentence) - topic) & keys)
        if n > best_n:
            best, best_n = sentence.strip(), n
    return best


def find_contradiction(points, explanation):
    """Deterministic: for each student sentence, take the reference point it matches best (shared key
    words, ignoring the topic and the opposite words themselves). If the student uses one word of an
    opposite pair (heats) and that point uses the other (cools), it's a mistake.
    Returns (point number, "You said X, but it should be that Y") or (None, None)."""
    topic = topic_stems(points)
    opposite_keys = {word_key(w) for w in OPPOSITE_SIDE}
    point_keys = [key_stems(p) - topic - opposite_keys for p in points]
    for sentence in re.split(r"(?<=[.!?])\s+|\n", explanation):
        sentence = sentence.strip()
        said_keys = key_stems(sentence) - topic - opposite_keys
        if not sentence or not said_keys:
            continue
        shared = [len(said_keys & k) for k in point_keys]
        best = max(range(len(points)), key=lambda j: shared[j])
        if shared[best] < CONTRADICTION_MIN_SHARED:
            continue
        mine, theirs = _sides(sentence), _sides(points[best])
        for n, sides in mine.items():
            other = theirs.get(n, set())
            if len(sides) == 1 and len(other) == 1 and sides != other:
                i = best + 1
                log(f"[mistake] contradiction with point {i}: student {sorted(mine[n])} vs notes {sorted(other)}")
                return i, you_said(sentence, as_that_clause(points[best], pronoun_candidates(points, i)))
    return None, None


# Names that keep their capital even when the notes only use them at the start of a sentence.
KNOWN_NAMES = set("""
London England Britain British English Scotland Wales Ireland Europe European Africa African Asia
Asian America American Australia Antarctica Arctic Atlantic Pacific Indian Amazon Sahara Nile
Mediterranean France French Germany German Rome Roman Romans Greece Greek Greeks Egypt Egyptian
Egyptians China Chinese Japan India Russia Spain Paris Earth Mars Jupiter Venus Saturn
Christian Christianity Muslim Islam Jewish Victorian Victorians Tudor Tudors Celsius
Fahrenheit Newton Einstein Darwin Shakespeare Parliament Monday Tuesday Wednesday Thursday Friday
Saturday Sunday January February March April June July August September October November December
St Mr Mrs Ms Dr
""".split())


def _proper_words(notes):
    """Capitalised words used in the middle of a sentence in the notes (London, Pepys, Paul's)."""
    found = set(KNOWN_NAMES)
    for sentence in re.split(r"(?<=[.!?])\s+|\n", notes or ""):
        sentence = BULLET_RE.sub("", sentence.strip())
        for w in re.findall(r"[A-Za-z']+", sentence)[1:]:
            if w[0].isupper():
                found.add(w)
    return found


def _lower_first(text, proper=()):
    """Lower-case the first letter, unless the first word is an acronym (DNA), a name used
    mid-sentence elsewhere in the notes (London), or starts a run of capitals (Samuel Pepys)."""
    text = BULLET_RE.sub("", text.strip())     # never keep a pasted bullet ("pRainforests")
    words = text.split(" ")
    first = words[0]
    bare = first.strip("\"'(,;:")
    nxt = words[1] if len(words) > 1 else ""
    if (bare.isupper() and len(bare) > 1) or bare in proper or (
            bare.lower() not in STOPWORDS and nxt[:1].isupper()):
        return text
    return text[:1].lower() + text[1:]


# Verbs that end a sentence's subject: "Tropical rainforests | are ...". Used to replace
# a leading "they/it/this" with the noun from the point before.
SUBJECT_VERBS = {"is", "are", "was", "were", "has", "have", "can", "will", "may", "get", "gets",
                 "give", "gives", "make", "makes", "keep", "keeps", "cause", "causes", "need", "needs",
                 "contain", "contains", "cover", "covers", "receive", "receives", "form", "forms",
                 "take", "takes", "help", "helps", "start", "starts", "pass", "passes", "absorb",
                 "absorbs", "break", "breaks", "travel", "travels", "add", "adds", "trap", "traps",
                 "grow", "grows", "live", "lives", "produce", "produces", "use", "uses"}
PRONOUNS = {"they", "it", "this", "these"}
# More verbs that end a subject ("The Great Fire of London | started ..."); words ending in -ed count too.
MORE_VERBS = {"spread", "spreads", "began", "begins", "burned", "burnt", "burns", "flows", "flow", "pushes",
              "push", "splits", "split", "opens", "open", "closes", "rises", "rise", "falls", "fall", "runs",
              "run", "moves", "move", "becomes", "become", "became", "led", "leads", "made", "built", "lasted",
              "destroyed", "described", "happens", "happened", "started", "starts", "carries", "carry"}
NOT_VERBS = {"red", "bed", "seed", "need", "speed", "shed", "hundred", "sacred", "naked", "wicked"}
# "this/these" + noun -> "the" ("This trapped heat ..." -> "the trapped heat ...").
# Followed by a verb it's a pronoun ("This keeps ..."): then the noun from the point before is used.
POINTER_WORDS = {"this", "these", "those"}
POINTER_VERBS = {"is", "are", "was", "were", "means", "makes", "keeps", "helps", "causes", "can",
                 "will", "has", "have", "leads", "allows", "gives", "traps", "happens", "shows"}


def _is_verb(word):
    w = word.lower().strip(",")
    return w in SUBJECT_VERBS or w in MORE_VERBS or (w.endswith("ed") and len(w) > 4 and w not in NOT_VERBS)


def subject_of(sentence):
    """The subject of a sentence: the words before its first verb ("Tropical rainforests",
    "The Great Fire of London")."""
    if not sentence:
        return None
    words = sentence.strip().rstrip(".!?").split()
    if words and words[0].lower() == "most":
        words = words[1:]
    for k in range(1, min(7, len(words))):
        if words[k - 1].endswith(","):
            return None                        # "After the fire, London ..." - not a simple subject
        if _is_verb(words[k]):
            subject = words[:k]
            return None if subject[0].lower() in PRONOUNS else subject
    return None


def _plural(subject):
    last = subject[-1].lower()
    return last.endswith("s") and not last.endswith(("ss", "us", "is")) or "and" in [w.lower() for w in subject]


def resolve_pronoun(words, candidates):
    """Leading "They/It/This ..." -> the noun it refers to: the first candidate sentence whose
    subject agrees in number (it/this -> singular, they/these -> plural).
    "This/These + noun" -> "the + noun"."""
    if isinstance(candidates, str) or candidates is None:
        candidates = [candidates]
    if len(words) < 2 or words[0].lower() not in PRONOUNS:
        return words
    if words[0].lower() in POINTER_WORDS and words[1].lower() not in POINTER_VERBS:
        return ["the"] + words[1:]
    want_plural = words[0].lower() in ("they", "these")
    for sentence in candidates:
        subject = subject_of(sentence)
        if subject and _plural(subject) == want_plural:
            return subject + words[1:]
    return words


# ---- One request at a time on the board (e.g. two Check Accuracy clicks queue up) ----
_board_lock = threading.Lock()


@contextlib.contextmanager
def board(task):
    """Run `task` on llama-server only when nothing else is using it."""
    if not _board_lock.acquire(blocking=False):
        log(f"[queue] {task} waits: the board is busy")
        started = time.time()
        _board_lock.acquire()
        log(f"[queue] {task} starts after waiting {time.time() - started:.1f} s")
    try:
        yield
    finally:
        _board_lock.release()

def coverage_words(covered, total):
    """How much was covered, in words (no exact counts), from the real share of points covered."""
    share = covered / total if total else 0
    if share >= 1:
        return "all of the key points"
    if share >= 0.8:
        return "nearly all of the key points"
    if share >= 0.6:
        return "most of the key points"
    if share >= 0.4:
        return "about half of the key points"
    if share > 0:
        return "a few of the key points"
    return "none of the key points yet"


def coach_opener(score):
    if score >= 10:
        return "Excellent!"
    if score >= 8:
        return "Strong explanation."
    if score >= 5:
        return "Good start."
    if score >= 1:
        return "You've made a start."
    return "Let's build this up together."


def as_that_clause(point, prev_point=None, proper=()):
    """'They get heavy rainfall, more than 2,000 mm every year.' ->
    'tropical rainforests get heavy rainfall, more than 2,000 mm every year'
    (a leading they/it/this becomes its noun, first letter lower-cased, full stop removed)."""
    words = resolve_pronoun(point.strip().rstrip(".!?").split(), prev_point)
    return _lower_first(" ".join(words), proper)


MISSED_LEADS = ["You didn't mention that", "You also left out that", "And it's worth adding that"]
NEXT_STEPS_ALL_COVERED = [
    "To take it further, try adding a real-world example.",
    "Challenge yourself: explain why this matters, not just what happens.",
    "Try teaching this to a friend and see if they can explain it back to you.",
]


def build_feedback(points, covered, mistakes, groups=None, wrong=None, explanation=""):
    """Score + short teacher-style feedback, using the key point sentences themselves.
    Score = share of the checklist lines covered (what the student sees), rounded half up,
    minus 2 only when there is a real mistake."""
    n = len(points)
    hits = len({i for i in covered if 1 <= i <= n})
    score = int(10 * hits / n + 0.5) if n else 0       # half up: 4/7 -> 5.71 -> 6, 5/10 -> 5 -> 5
    if mistakes:
        score = max(0, score - 2)
    got = [{"point": points[i - 1]} for i in range(1, n + 1) if i in covered]
    missed = [{"point": points[i - 1]} for i in range(1, n + 1) if i not in covered]

    # Coach style: opener + coverage, praise one thing, a mistake to correct, up to 3 missed
    # points (varied wording), then one next step.
    def clause(i):
        """Point i (1-based) as a "that ..." clause. A leading It/They becomes the topic noun
        (the first point's subject), or else the nearest earlier subject that agrees in number."""
        return as_that_clause(points[i - 1], pronoun_candidates(points, i), proper)

    proper = _proper_words("\n".join(points + [explanation]))   # names in the notes or the explanation
    covered_ids = [i for i in range(1, n + 1) if i in covered]
    # the point already named in "One thing to correct" isn't listed again as missed
    missed_ids = [i for i in range(1, n + 1) if i not in covered and i != wrong]
    parts = [coach_opener(score), f"You covered {coverage_words(len(got), n)}."]
    if covered_ids:
        parts.append(f"You explained well that {clause(covered_ids[0])}.")
    if mistakes:
        parts.append(f"One thing to correct: {_lower_first(mistakes.strip().rstrip('.!? '), proper)}.")
    for lead, i in zip(MISSED_LEADS, missed_ids):
        parts.append(f"{lead} {clause(i)}.")
    if len(missed_ids) > len(MISSED_LEADS):
        parts.append("There are a couple of other points in your notes worth looking at too.")
    if missed_ids:                             # "this" when only one missed point is listed
        parts.append(f"Next time, try adding {'this' if len(missed_ids) == 1 else 'these'} and explain it again.")
    elif mistakes:
        parts.append("Next time, fix this and explain it again.")
    else:
        parts.append(random.choice(NEXT_STEPS_ALL_COVERED))
    summary = " ".join(parts)

    spoken = [summary]                         # the score and the checklist aren't read out
    return {
        "score": score,
        "summary": summary,
        "fix": "",                             # the mistake is now inside the summary

        "covered": got,
        "missed": missed,
        "speech": " ".join(x for x in spoken if x),
        "feedback": "\n".join(x for x in [f"Score: {score}/10"] + spoken if x),
    }


def ask_llm(prompt, max_tokens, temperature=0.2, timeout=180):
    """One chat request to llama-server; returns the reply text (raises on failure)."""
    req = urllib.request.Request(
        LLM_URL,
        data=json.dumps({
            "messages": [{"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": temperature,
            "repeat_penalty": 1.15,
            "chat_template_kwargs": {"enable_thinking": False},
        }).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        result = json.loads(resp.read().decode("utf-8"))
    return result["choices"][0]["message"]["content"].strip()

# The page lives in poc.html next to this file. It's read on every request (as bytes),
# so edits show up on a browser refresh without restarting the server.
HERE = os.path.dirname(os.path.abspath(__file__))
POC_HTML = os.path.join(HERE, "poc.html")
ICON = os.path.join(HERE, "icon.png")


def read_file(path):
    with open(path, "rb") as f:
        return f.read()


LED_TEST_HTML = b"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8" />
  <title>LED face test</title>
  <style>
    body { font-family: sans-serif; max-width: 640px; margin: 32px auto; padding: 0 16px; }
    button { padding: 12px 18px; font-size: 16px; margin: 0 8px 8px 0; }
    #result { font-family: monospace; white-space: pre-wrap; }
  </style>
</head>
<body>
  <h2>LED face test</h2>
  <p>Each button sends that state straight to the board. Watch the LED matrix.</p>
  <div id="buttons"></div>
  <p id="result">Click a state.</p>
  <script>
    ["idle", "listening", "thinking", "speaking", "marking", "offline"].forEach((s) => {
      const b = document.createElement("button");
      b.textContent = s;
      b.onclick = async () => {
        const out = document.getElementById("result");
        out.textContent = "Sending " + s + "...";
        try {
          const r = await fetch("/led", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ state: s, test: true })
          });
          const d = await r.json();
          out.textContent = (d.ok ? "OK: " : "FAILED: ") + s + "\\n" + (d.detail || d.error || "");
        } catch (e) {
          out.textContent = "FAILED: poc_server not reachable (" + e.message + ")";
        }
      };
      document.getElementById("buttons").appendChild(b);
    });
  </script>
</body>
</html>
"""


class Handler(BaseHTTPRequestHandler):
    def send_json(self, code, obj):
        out = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def do_GET(self):
        if self.path == "/api/status":
            self.send_json(200, board_status())
            return
        if self.path == "/api/phone":
            self.send_json(200, PHONE)          # {"url", "svg"} when phones can connect, else {}
            return
        try:
            if self.path == "/":
                body, kind = read_file(POC_HTML), "text/html; charset=utf-8"
            elif self.path == "/led-test":
                body, kind = LED_TEST_HTML, "text/html; charset=utf-8"
            elif self.path == "/icon.png":
                body, kind = read_file(ICON), "image/png"
            else:
                self.send_response(404)
                self.end_headers()
                return
        except OSError as exc:
            self.send_json(500, {"error": f"Could not read the page file: {exc}"})
            return
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if self.path == "/transcribe":
            self.handle_transcribe()
            return
        if self.path == "/extract":
            self.handle_extract()
            return
        try:
            length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(body, dict):
                raise ValueError("JSON body must be an object")
        except (ValueError, UnicodeDecodeError) as exc:
            self.send_json(400, {"error": f"Bad request: {exc}"})
            return

        if self.path == "/check":
            self.handle_check(body)
        elif self.path == "/speak":
            self.handle_speak(body)
        elif self.path == "/keypoints":
            text = str(body.get("text") or "")[:MAX_REFERENCE_CHARS]
            if not text.strip():
                self.send_json(400, {"error": "Reference Note is empty"})
                return
            numbered = is_numbered_list(text)
            key = hashlib.sha256(text.encode("utf-8")).hexdigest()   # the full note text
            cached = key in KEY_POINTS_CACHE
            if not cached:
                # already a numbered list: use it as it is; otherwise split it into key points
                KEY_POINTS_CACHE[key] = parse_points(text) if numbered else make_key_points(text)
            points, groups = KEY_POINTS_CACHE[key]
            if not points:
                self.send_json(400, {"error": f"No sentences of {MIN_POINT_WORDS}+ words found"})
                return
            log(f"[points] {len(points)} key points ({'from cache' if cached else 'made'}"
                f"{', note was already a numbered list' if numbered else ''}) - note {key[:12]}")
            self.send_json(200, {"points": points, "box": number_points(points, groups), "numbered": numbered})
        elif self.path == "/led":
            state = str(body.get("state") or "")
            why = str(body.get("why") or "page")[:60]
            if state not in LED_STATES:
                self.send_json(400, {"error": f"Unknown LED state '{state}'"})
                return
            if body.get("test"):               # LED test page: send exactly this, now, and report back
                ok, detail = send_led(state)
                log(f"[led] {state:<9} <- test page: {'OK' if ok else 'FAILED ' + detail}")
                self.send_json(200 if ok else 502, {"ok": ok, "detail": detail})
                return
            led(state, why)
            self.send_json(200, {"ok": True})
        else:
            self.send_response(404)
            self.end_headers()

    def handle_check(self, body):
        reference = str(body.get("reference") or "").strip()
        explanation = str(body.get("explanation") or "").strip()
        if not reference:
            self.send_json(400, {"error": "Reference Note is empty"})
            return
        if not explanation:
            self.send_json(400, {"error": "Your Explanation is empty"})
            return
        if len(explanation) > MAX_EXPLANATION_CHARS:
            self.send_json(400, {
                "error": f"Explanation is too long ({len(explanation)} characters). "
                         f"Please keep it under {MAX_EXPLANATION_CHARS}."
            })
            return
        points, groups = parse_points(reference[:MAX_REFERENCE_CHARS])
        if not points:
            self.send_json(400, {"error": "Reference Note has no readable points"})
            return
        numbered = "\n".join(f"{i}. {p}" for i, p in enumerate(points, 1))

        prompt = (
            "Check which numbered points the Student Explanation covers.\n"
            "Reply with EXACTLY these two lines and nothing else:\n"
            "Covered: <numbers of the points the student explained, e.g. 1, 3, or None>\n"
            "Mistake: student said <the student's wrong claim, in their words> | correct: <the right "
            "version from the notes>   (only for something the student says that CONTRADICTS the notes: "
            "wrong place, wrong amount, opposite claim; otherwise write: Mistake: None)\n"
            "A point is NOT covered if the student says something that contradicts it.\n"
            "A point counts as covered if the student explains the same idea in their own words. "
            "Different wording is fine.\n\n"
            f"{EXAMPLE}\n"
            "Now do this one.\n"
            f"Points:\n{numbered}\n"
            f"Student Explanation: {explanation}\n"
            "Reply:"
        )
        global _llm_online
        led("thinking", "marking started")
        with board("marking"):                 # one marking request on the board at a time
            try:
                text = ask_llm(prompt, max_tokens=80, temperature=0)   # same answer every time; room for a mistake
            except urllib.error.HTTPError as exc:
                led("idle", "llama-server error")
                detail = exc.read().decode("utf-8", "replace")
                if "context" in detail.lower():
                    self.send_json(400, {"error": "Too much text, shorten it"})
                else:
                    self.send_json(502, {"error": f"LLM error {exc.code}: {detail[:300]}"})
                return
            except Exception as exc:
                _llm_online = False
                led("offline", "llama-server unreachable")
                self.send_json(502, {"error": f"Could not reach llama-server: {exc}"})
                return

            model_covered, mistakes = parse_reply(text, len(points))
            covered = keyword_check(points, model_covered, explanation)
            log(f"[mark] model said covered {model_covered}, after word checks {covered}")
            # One mistake at most (one -2 penalty), best evidence first:
            # 1. an opposite word (heats vs cools), 2. a yes/no check that found the student saying something
            # different, 3. the model's own "student said ... | correct: ..." if the student really said it.
            model_mistake = check_model_mistake(mistakes, explanation, points)
            det_point, det_text = find_contradiction(points, explanation)
            if det_point in covered:
                covered.remove(det_point)          # contradicted: no need to spend a yes/no check on it
            covered, wrong = verify_covered(
                points, covered, explanation,
                lambda p: ask_llm(p, max_tokens=3, temperature=0, timeout=60))
            if det_point:
                wrong, mistakes = det_point, det_text
            elif wrong:
                said = student_sentence_about(points, wrong, explanation)
                mistakes = (you_said(said, as_that_clause(points[wrong - 1], pronoun_candidates(points, wrong)))
                            if said else model_mistake)
            else:
                mistakes = model_mistake
            if wrong in covered:
                covered.remove(wrong)              # a contradicted point isn't covered
            if mistakes and not mistake_is_shown(mistakes, explanation, points):
                mistakes, wrong = None, None       # no correction and no -2; the point stays in "missed"
            if wrong or mistakes:
                log(f"[mark] after checks: covered {covered}, mistake {mistakes!r}")

        led("marking", "score ready")
        self.send_json(200, build_feedback(points, covered, mistakes, groups, wrong, explanation))

    def handle_extract(self):
        """Raw file bytes in the body, name in X-Filename -> {"text", "filename", "count", "unit", ...}."""
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        filename = urllib.parse.unquote(self.headers.get("X-Filename", "") or "file")
        explanation = urllib.parse.unquote(self.headers.get("X-Explanation", ""))[:MAX_EXPLANATION_CHARS]
        if length > MAX_UPLOAD_BYTES:
            self.send_json(413, {"error": f"{filename} is too big (max 25 MB)."})
            return
        raw = self.rfile.read(length) if length > 0 else b""
        try:
            text, info = extract_reference(filename, raw, explanation)
        except ValueError as exc:
            log(f"[file] {filename}: {exc}")
            self.send_json(400, {"error": str(exc)})
            return
        log(f"[file] {filename}: {str(info['count']) + ' ' + info['unit'] + ', ' if info['count'] else ''}{info['chars']} chars"
            f"{' (trimmed to the most relevant parts)' if info['trimmed'] else ''}")
        self.send_json(200, dict(info, text=text))

    def handle_transcribe(self):
        try:
            length = int(self.headers.get("Content-Length", 0))
        except ValueError:
            length = 0
        kind = self.headers.get("Content-Type", "?")
        log(f"[stt] received {length} bytes ({kind})")
        if length <= 0:
            self.send_json(400, {"error": "No audio received (the recording is empty)"})
            return
        if length > MAX_AUDIO_BYTES:
            self.send_json(400, {"error": "Recording too long, keep it under a few minutes"})
            return
        audio = self.rfile.read(length)
        try:                                   # keep the last one so it can be played back
            with open(LAST_RECORDING, "wb") as f:
                f.write(audio)
            log(f"[stt] saved {LAST_RECORDING}")
        except OSError as exc:
            log(f"[stt] could not save {LAST_RECORDING}: {exc}")
        if stt is None:
            self.send_json(500, {"error": "Speech-to-text not installed. Run: pip install faster-whisper"})
            return
        try:
            text, info = stt.transcribe_bytes(audio, log=log)
        except Exception as exc:
            log(f"[stt] failed: {exc!r}")
            self.send_json(500, {"error": f"Could not transcribe: {exc}"})
            return
        log(f"[stt] result: {text!r}")
        self.send_json(200, {"text": text, **info})

    def handle_speak(self, body):
        text = str(body.get("text") or "").strip()
        if not text:
            self.send_json(400, {"error": "No text provided"})
            return
        if not ELEVEN_KEY:
            self.send_json(500, {"error": "API_KEY not set"})
            return

        req = urllib.request.Request(
            f"https://api.elevenlabs.io/v1/text-to-speech/{ELEVEN_VOICE}",
            data=json.dumps({"text": text, "model_id": ELEVEN_MODEL}).encode("utf-8"),
            headers={
                "xi-api-key": ELEVEN_KEY,
                "Content-Type": "application/json",
                "Accept": "audio/mpeg",
                "User-Agent": "uno-q-study-buddy/1.0",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                audio = resp.read()
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Content-Length", str(len(audio)))
            self.end_headers()
            self.wfile.write(audio)
        except Exception as exc:
            self.send_json(502, {"error": str(exc)})

    def log_message(self, fmt, *args):
        return


# ---------- Using the app from a phone on the same Wi-Fi / hotspot ----------
#   HOST=0.0.0.0   listen on the network too (default 127.0.0.1: this laptop only)
#   HTTPS=1        also serve https on HTTPS_PORT (default 8443) with a self-signed certificate,
#                  because phone browsers only allow the microphone on https
#   python poc_server.py --phone   is short for HOST=0.0.0.0 HTTPS=1
HOST = os.environ.get("HOST", "127.0.0.1")
PORT = int(os.environ.get("PORT", "8000"))
HTTPS = os.environ.get("HTTPS", "").lower() in ("1", "true", "yes", "on")
HTTPS_PORT = int(os.environ.get("HTTPS_PORT", "8443"))
CERT_DIR = os.path.join(HERE, "cert")         # ignored by git
PHONE = {}                                    # what /api/phone returns (filled in at startup)


def local_ip():
    """This laptop's address on the Wi-Fi / hotspot. Connecting a UDP socket sends no packets;
    it only asks Windows which network interface would be used."""
    for target in ("10.255.255.255", "192.168.255.255"):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect((target, 1))
                ip = s.getsockname()[0]
                if not ip.startswith("127."):
                    return ip
        except OSError:
            pass
    try:
        ip = socket.gethostbyname(socket.gethostname())
        return None if ip.startswith("127.") else ip
    except OSError:
        return None


def ensure_cert(ip):
    """Self-signed certificate for localhost + this laptop's IP, made once and remade only
    if the IP changes (e.g. a different hotspot). Returns (cert_path, key_path)."""
    cert, key, ips_file = (os.path.join(CERT_DIR, n) for n in ("cert.pem", "key.pem", "ips.txt"))
    ips = sorted({"127.0.0.1", ip} - {None})
    try:
        if os.path.exists(cert) and os.path.exists(key) and open(ips_file).read().split() == ips:
            return cert, key
    except OSError:
        pass
    os.makedirs(CERT_DIR, exist_ok=True)
    try:
        import datetime
        import ipaddress
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        from cryptography.x509.oid import NameOID
    except ImportError:
        sys.exit("HTTPS needs the cryptography package. Run:  pip install cryptography")
    pkey = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Pocket Professor (local)")])
    now = datetime.datetime.now(datetime.timezone.utc)
    alt = [x509.DNSName("localhost")] + [x509.IPAddress(ipaddress.ip_address(a)) for a in ips]
    certificate = (x509.CertificateBuilder()
                   .subject_name(name).issuer_name(name).public_key(pkey.public_key())
                   .serial_number(x509.random_serial_number())
                   .not_valid_before(now - datetime.timedelta(days=1))
                   .not_valid_after(now + datetime.timedelta(days=825))
                   .add_extension(x509.SubjectAlternativeName(alt), critical=False)
                   .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
                   .sign(pkey, hashes.SHA256()))
    with open(key, "wb") as f:
        f.write(pkey.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                   serialization.NoEncryption()))
    with open(cert, "wb") as f:
        f.write(certificate.public_bytes(serialization.Encoding.PEM))
    with open(ips_file, "w") as f:
        f.write(" ".join(ips))
    print(f"Made a self-signed certificate for {', '.join(ips)} in {CERT_DIR}")
    return cert, key


def print_qr(url):
    """QR code in the terminal (needs `pip install segno`); returns an SVG of it for the page."""
    try:
        import segno
    except ImportError:
        print("  (pip install segno to get a QR code here and on the page)")
        return None
    qr = segno.make(url, error="m")
    if os.name == "nt":
        os.system("")                          # turns on colour codes in older Windows consoles
    try:
        qr.terminal(border=2)
    except Exception as exc:                   # e.g. output redirected to a file
        print(f"  (couldn't draw the QR code in this terminal: {exc})")
    return qr.svg_inline(scale=5, border=2, dark="#22272b", light="#f3efe6")


class QuietServer(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        # A phone that hasn't accepted the certificate yet just drops the connection: not an error.
        if isinstance(sys.exc_info()[1], (ssl.SSLError, ConnectionError, TimeoutError)):
            return
        super().handle_error(request, client_address)


def https_server(host, port, cert, key):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    server = QuietServer((host, port), Handler)
    # The TLS handshake happens in each request's own thread, so one slow phone can't block the rest.
    server.socket = ctx.wrap_socket(server.socket, server_side=True, do_handshake_on_connect=False)
    return server


if __name__ == "__main__":
    if "--phone" in sys.argv[1:]:
        HOST, HTTPS = "0.0.0.0", True
    threading.Thread(target=preload_stt, daemon=True).start()  # first Record click is then fast
    start_led()

    servers = [QuietServer((HOST, PORT), Handler)]
    print(f"running the server on http://127.0.0.1:{PORT}  (open this on the laptop)")
    ip = local_ip() if HOST != "127.0.0.1" else None
    if HTTPS:
        cert, key = ensure_cert(ip)
        servers.append(https_server(HOST, HTTPS_PORT, cert, key))
        print(f"https is on:  https://127.0.0.1:{HTTPS_PORT}")
    if HOST != "127.0.0.1":
        if not ip:
            print("Couldn't find this laptop's Wi-Fi address. Is it connected to Wi-Fi or a hotspot?")
        else:
            phone_url = f"https://{ip}:{HTTPS_PORT}" if HTTPS else f"http://{ip}:{PORT}"
            print(f"\nOn your phone (same Wi-Fi / hotspot), open:  {phone_url}")
            if not HTTPS:
                print("  Note: phone browsers only allow the microphone on https. Use --phone (or HTTPS=1).")
            PHONE.update(url=phone_url, svg=print_qr(phone_url))
            print("Anyone on this network can open the page while it runs.\n")

    for extra in servers[1:]:
        threading.Thread(target=extra.serve_forever, daemon=True).start()
    try:
        servers[0].serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")
