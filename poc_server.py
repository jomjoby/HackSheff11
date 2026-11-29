import contextlib
import hashlib
import json
import os
import queue
import re
import subprocess
import threading
import time
import urllib.error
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
        time.sleep(5)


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
BULLET_RE = re.compile(r"^\s*(?:[-*•]+|\(?\d+[.):]|\d+\s*-)\s*")
NONE_WORDS = {"", "none", "no", "nothing", "n/a", "na", "-"}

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
    "Mistakes: Chlorophyll is green, not red.\n"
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
    ["near", "close", "nearby"],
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


def key_stems(text):
    """Key words of a text, cut to their first few letters (stopwords dropped, synonyms merged)."""
    words = re.findall(r"[a-z]+", text.lower())
    return {word_key(w) for w in words if len(w) >= 3 and w not in STOPWORDS}


def topic_stems(points):
    """Words in more than half the points (e.g. 'earthquake'): they don't show a point was covered."""
    if len(points) < 3:
        return set()
    counts = {}
    for point in points:
        for stem in key_stems(point):
            counts[stem] = counts.get(stem, 0) + 1
    return {stem for stem, n in counts.items() if n > len(points) / 2}


def keyword_check(points, covered, explanation):
    """Safety nets on the model's answer, using key words shared with the explanation:
    - rescue: a point marked missed counts as covered if >= 60% of its key words match
    - reject: a point marked covered moves to missed if <= 20% match (topic words ignored),
      or if none of its DISTINCTIVE key words (not in any other point) are in the explanation
      and its overall match is under 60%"""
    said = key_stems(explanation)
    topic = topic_stems(points)
    all_keys = [key_stems(p) for p in points]
    result = []
    for i, point in enumerate(points, 1):
        keys = all_keys[i - 1]
        if i in covered:
            specific = (keys - topic) or keys
            others = set().union(*(k for j, k in enumerate(all_keys, 1) if j != i))
            distinctive = keys - others        # e.g. large / water / waste, not intestine
            overall = len(keys & said) / len(keys) if keys else 0
            if distinctive and not (distinctive & said) and overall < RESCUE_MATCH:
                continue                       # its own ideas never came up
            if not specific or len(specific & said) / len(specific) > REJECT_MATCH:
                result.append(i)
        elif keys and len(keys & said) / len(keys) >= RESCUE_MATCH:
            result.append(i)
        else:
            # A specific word that only this point uses (5+ letters: equator, rainfall) is strong evidence.
            others = set().union(*(k for j, k in enumerate(all_keys, 1) if j != i))
            hits = (long_stems(point) - others) & said
            if hits:
                log(f"[mark] point {i} rescued by its distinctive word(s) {sorted(hits)}")
                result.append(i)
    return result


def long_stems(text):
    """Like key_stems, but only from words of 5+ letters."""
    words = re.findall(r"[a-z]+", text.lower())
    return {word_key(w) for w in words if len(w) >= 5 and w not in STOPWORDS}


MAX_KEY_POINTS = 10
KEY_POINTS_CACHE = {}      # sha256 of the FULL note text -> (points, groups)
MIN_POINT_WORDS = 4        # sentences shorter than this are dropped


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
        m = re.match(r"\s*\**\s*(covered|mistakes)\s*\**\s*:\s*(.*)", line, re.IGNORECASE)
        if m and m.group(1).lower() not in fields:
            fields[m.group(1).lower()] = m.group(2).strip().strip("*").strip()

    covered = sorted({int(x) for x in re.findall(r"\d+", fields.get("covered", "")) if 1 <= int(x) <= n})
    mistakes = first_sentence(fields.get("mistakes", ""))
    if mistakes.lower().rstrip(".!") in NONE_WORDS:
        mistakes = None
    return covered, mistakes


def _lower_first(text):
    """Lower-case the first letter unless the first word is an acronym (e.g. DNA)."""
    first = text.split(" ", 1)[0]
    return text if first.isupper() and len(first) > 1 else text[:1].lower() + text[1:]


# Verbs that end a sentence's subject: "Tropical rainforests | are ...". Used to replace
# a leading "they/it/this" with the noun from the point before.
SUBJECT_VERBS = {"is", "are", "was", "were", "has", "have", "can", "will", "may", "get", "gets",
                 "give", "gives", "make", "makes", "keep", "keeps", "cause", "causes", "need", "needs",
                 "contain", "contains", "cover", "covers", "receive", "receives", "form", "forms",
                 "take", "takes", "help", "helps", "start", "starts", "pass", "passes", "absorb",
                 "absorbs", "break", "breaks", "travel", "travels", "add", "adds", "trap", "traps",
                 "grow", "grows", "live", "lives", "produce", "produces", "use", "uses"}
PRONOUNS = {"they", "it", "this", "these"}
# "this/these" + noun -> "the" ("This trapped heat ..." -> "the trapped heat ...").
# Followed by a verb it's a pronoun ("This keeps ..."): then the noun from the point before is used.
POINTER_WORDS = {"this", "these", "those"}
POINTER_VERBS = {"is", "are", "was", "were", "means", "makes", "keeps", "helps", "causes", "can",
                 "will", "has", "have", "leads", "allows", "gives", "traps", "happens", "shows"}


def subject_of(sentence):
    """The subject of a sentence: the words before its first verb ("Tropical rainforests")."""
    if not sentence:
        return None
    words = sentence.strip().rstrip(".!?").split()
    if words and words[0].lower() == "most":
        words = words[1:]
    for k in range(1, min(5, len(words))):
        if words[k].lower() in SUBJECT_VERBS:
            subject = words[:k]
            return None if subject[0].lower() in PRONOUNS else subject
    return None


def resolve_pronoun(words, prev_point):
    """Leading "They/It/This ..." -> the noun it refers to (from the point before).
    "This/These + noun" -> "the + noun"."""
    if len(words) < 2 or words[0].lower() not in PRONOUNS:
        return words
    if words[0].lower() in POINTER_WORDS and words[1].lower() not in POINTER_VERBS:
        return ["the"] + words[1:]
    subject = subject_of(prev_point)
    return subject + words[1:] if subject else words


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

MAX_MISSED_IN_SUMMARY = 2


def as_that_clause(point, prev_point=None):
    """'They get heavy rainfall, more than 2,000 mm every year.' ->
    'tropical rainforests get heavy rainfall, more than 2,000 mm every year'
    (a leading they/it/this becomes its noun, first letter lower-cased, full stop removed)."""
    words = resolve_pronoun(point.strip().rstrip(".!?").split(), prev_point)
    return _lower_first(" ".join(words))


def build_feedback(points, covered, mistakes, groups=None):
    """Score + short teacher-style feedback, using the key point sentences themselves.
    Score = share of sentences covered; the parts of a split sentence (3a, 3b) count half each."""
    n = len(points)
    groups = groups or list(range(1, n + 1))
    size = {g: groups.count(g) for g in groups}
    earned = sum(1 / size[groups[i - 1]] for i in covered)
    score = int(10 * earned / len(size) + 0.5)
    if mistakes:
        score = max(0, score - 2)
    got = [{"point": points[i - 1]} for i in range(1, n + 1) if i in covered]
    missed = [{"point": points[i - 1]} for i in range(1, n + 1) if i not in covered]

    opener = ("Great job!" if score >= 8 else "Good start!" if score >= 5
              else "Good effort, let's build on this.")
    if missed:
        to_mention = [as_that_clause(points[i - 1], points[i - 2] if i > 1 else None)
                      for i in range(1, n + 1) if i not in covered][:MAX_MISSED_IN_SUMMARY]
        summary = (f"{opener} You covered {len(got)} of the {n} key points. "
                   f"To improve, mention {', and '.join('that ' + m for m in to_mention)}.")
    else:
        summary = f"{opener} You covered every key point."
    fix = f"One thing to fix: {mistakes.rstrip('.!? ')}." if mistakes else ""

    spoken = [summary, fix]                    # the score and the checklist aren't read out
    return {
        "score": score,
        "summary": summary,
        "fix": fix,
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

HTML = rb"""<!DOCTYPE html>
<html>
<head>
  <meta charset="utf-8" />
  <title>UNO Q Study Buddy PoC</title>
  <style>
    body { font-family: sans-serif; max-width: 640px; margin: 32px auto; padding: 0 16px; }
    textarea { width: 100%; height: 85px; margin-bottom: 10px; }
    button { padding: 10px 16px; font-size: 15px; }
    button:disabled { opacity: 0.5; }
    #out { background: #f3f3f3; padding: 12px; display: none; }
    #out p { margin: 0 0 8px; }
    #score { font-size: 40px; font-weight: bold; margin: 0 0 8px; }
    .small { font-size: 13px; }
    #points { height: 110px; }
    #pointsStatus { margin: 2px 0 4px; color: #555; }
    #checklist { list-style: none; padding: 0; margin: 0 0 10px; font-size: 14px; }
    #checklist li { margin: 0 0 4px; }
    #checklist .ok { color: #1a7f37; }
    #checklist .miss { color: #c00; }
    #error { color: #c00; font-weight: bold; }
  </style>
</head>
<body>
  <h2>UNO Q Study Buddy (PoC)</h2>
  <label><b>Reference Note:</b></label>
  <textarea id="ref"></textarea>
  <!-- Key points are still made automatically and used for marking, just not shown. -->
  <p id="pointsStatus" hidden></p>
  <textarea id="points" hidden></textarea>
  <label><b>Your Explanation:</b></label>
  <textarea id="exp"></textarea>
  <button id="recBtn" onclick="toggleRecord()">&#127908; Record</button>
  <button id="checkBtn" onclick="check()">Check Accuracy</button>
  <button onclick="speak()">Replay Audio</button>
  <button onclick="stopAudio()">Stop Audio</button>
  <p id="status">Idle</p>
  <p id="error"></p>
  <div id="out">
    <div id="score"></div>
    <p id="summary"></p>
    <ul id="checklist"></ul>
    <p id="fix"></p>
  </div>
  <audio id="player"></audio>
  <script>
    const $ = (id) => document.getElementById(id);

    // Tiny silent WAV, used to "unlock" the <audio> element during the click.
    function silentWavUrl() {
      const n = 80, buf = new ArrayBuffer(44 + n * 2), v = new DataView(buf);
      const str = (o, s) => { for (let i = 0; i < s.length; i++) v.setUint8(o + i, s.charCodeAt(i)); };
      str(0, "RIFF"); v.setUint32(4, 36 + n * 2, true); str(8, "WAVEfmt ");
      v.setUint32(16, 16, true); v.setUint16(20, 1, true); v.setUint16(22, 1, true);
      v.setUint32(24, 8000, true); v.setUint32(28, 16000, true);
      v.setUint16(32, 2, true); v.setUint16(34, 16, true);
      str(36, "data"); v.setUint32(40, n * 2, true);
      return URL.createObjectURL(new Blob([buf], { type: "audio/wav" }));
    }

    // Tell the LED face what's happening (ignored if the board isn't connected).
    function led(state, why) {
      fetch("/led", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ state, why: why || "page" })
      }).catch(() => {});
    }

    // The voice plays here in the browser, so the audio events drive the speaking face.
    // isVoice is false while the silent unlock clip plays, so that clip never moves the face.
    let isVoice = false;
    const player = $("player");
    player.addEventListener("play", () => { if (isVoice) led("speaking", "audio play"); });
    player.addEventListener("ended", () => { if (isVoice) led("idle", "audio ended"); });
    player.addEventListener("error", () => { if (isVoice) led("idle", "audio error"); });

    function stopAudio() {
      if (isVoice && !player.paused) { player.pause(); led("idle", "Stop Audio"); }
      if (window.speechSynthesis && speechSynthesis.speaking) speechSynthesis.cancel();   // fires "end"
    }

    // Must run synchronously inside a click handler.
    function unlockAudio() {
      isVoice = false;
      player.src = silentWavUrl();
      const p = player.play();
      if (p) p.then(() => player.pause()).catch(() => {});
      if (window.speechSynthesis) speechSynthesis.speak(new SpeechSynthesisUtterance(""));
    }

    function browserSpeak(text) {
      if (!window.speechSynthesis) return false;
      speechSynthesis.cancel();
      const u = new SpeechSynthesisUtterance(text);
      u.addEventListener("start", () => led("speaking", "browser voice start"));
      u.addEventListener("end", () => led("idle", "browser voice end"));
      u.addEventListener("error", () => led("idle", "browser voice error"));
      speechSynthesis.speak(u);
      return true;
    }

    async function speak() {
      const text = speechText;
      if (!text) return;
      const status = $("status");
      status.textContent = "Done - generating audio...";
      let blob;
      try {
        const r = await fetch("/speak", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ text })
        });
        if (!r.ok) {
          const err = await r.json().catch(() => ({}));
          throw new Error(err.error || "TTS failed");
        }
        blob = await r.blob();
      } catch (e) {
        // Offline or no API key: use the browser's built-in voice.
        if (browserSpeak(text)) {
          status.textContent = "Done (browser voice: " + e.message + ")";
        } else {
          status.textContent = "Done (audio error: " + e.message + ")";
          led("idle", "no voice available");
        }
        return;
      }
      stopAudio();
      isVoice = true;
      player.src = URL.createObjectURL(blob);
      try {
        await player.play();                 // the "play" event sends "speaking"
        status.textContent = "Done";
      } catch (e) {
        led("idle", "autoplay blocked");
        status.textContent = "Done - click Replay Audio to hear it";
      }
    }

    let recorder = null;

    async function toggleRecord() {
      const btn = $("recBtn"), status = $("status"), error = $("error");
      if (recorder && recorder.state === "recording") { recorder.stop(); return; }
      error.textContent = "";
      if (!navigator.mediaDevices || !window.MediaRecorder) {
        error.textContent = "Error: this browser can't record here (open the page at http://127.0.0.1:8000).";
        return;
      }
      let stream;
      try {
        stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      } catch (e) {
        error.textContent = "Error: microphone blocked or not found (" + e.message + ")";
        return;
      }
      const chunks = [];
      recorder = new MediaRecorder(stream);
      recorder.ondataavailable = (e) => { if (e.data.size) chunks.push(e.data); };
      let startedAt = 0;
      recorder.onstop = async () => {
        stream.getTracks().forEach((t) => t.stop());
        btn.innerHTML = "&#127908; Record";
        const seconds = (Date.now() - startedAt) / 1000;
        const blob = new Blob(chunks, { type: recorder.mimeType });
        if (blob.size === 0 || seconds < 0.5) {
          error.textContent = "Error: recording is " + (blob.size === 0 ? "empty" : "too short (" +
            seconds.toFixed(1) + " s)") + ". Click Record, speak, then click Stop.";
          status.textContent = "Idle";
          led("idle", "recording too short");
          return;
        }
        btn.disabled = true;
        status.textContent = "Transcribing " + seconds.toFixed(1) + " s (" + Math.round(blob.size / 1024) + " KB)...";
        led("thinking", "transcribing");
        try {
          const r = await fetch("/transcribe", {
            method: "POST",
            headers: { "Content-Type": recorder.mimeType || "audio/webm" },
            body: blob
          });
          const data = await r.json().catch(() => ({}));
          if (!r.ok) throw new Error(data.error || ("Server error " + r.status));
          if (!data.text) {
            const quiet = data.peak !== undefined && data.peak < 0.02;
            throw new Error("Didn't catch that (" + data.seconds + " s, peak volume " + data.peak + ")" +
              (quiet ? " - the mic seems silent: check which microphone Chrome is using." : ", try again"));
          }
          const exp = $("exp");
          exp.value = (exp.value.trim() + " " + data.text).trim();
          status.textContent = "Idle";
        } catch (e) {
          error.textContent = "Error: " + e.message;
          status.textContent = "Idle";
        } finally {
          btn.disabled = false;
          led("idle", "transcribe finished");
        }
      };
      recorder.start();
      startedAt = Date.now();
      led("listening", "Record pressed");
      btn.innerHTML = "&#9632; Stop";
      status.textContent = "Recording... click Stop when you're done";
    }

    let speechText = "";     // what Replay Audio reads: summary and fix

    function showFeedback(data) {
      $("score").textContent = "Score: " + data.score + "/10";
      $("summary").textContent = data.summary;
      $("fix").textContent = data.fix || "";
      const list = $("checklist");
      list.textContent = "";
      const add = (item, ok) => {
        const li = document.createElement("li");
        li.className = ok ? "ok" : "miss";
        li.textContent = String.fromCharCode(ok ? 10003 : 10007) + " " + item.point;   // check or cross + the full point
        list.appendChild(li);
      };
      data.covered.forEach((c) => add(c, true));
      data.missed.forEach((m) => add(m, false));
      $("out").style.display = "block";
      speechText = data.speech;
    }

    // ---- Key points: made automatically when the Reference Note changes ----
    let pointsFor = null;      // the note text the key points box was made from
    let pointsJob = null;      // { text, promise } while key points are being made
    let pointsTimer = null;
    let pasted = false;

    // Make key points for the current note. Returns a promise that resolves when they're in the box.
    function makePoints(force) {
      clearTimeout(pointsTimer);
      const text = $("ref").value;
      const pstatus = $("pointsStatus");
      if (!text.trim()) {
        pointsFor = text;
        pstatus.textContent = "Paste or type a Reference Note above.";
        return Promise.resolve();
      }
      if (!force && text === pointsFor) return Promise.resolve();          // already done
      if (!force && pointsJob && pointsJob.text === text) return pointsJob.promise;   // in progress
      pstatus.textContent = "Preparing key points...";
      const promise = (async () => {
        try {
          const r = await fetch("/keypoints", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({ text })
          });
          const data = await r.json().catch(() => ({}));
          if (!r.ok) throw new Error(data.error || ("Server error " + r.status));
          if ($("ref").value !== text) return;   // the note changed meanwhile; a newer job takes over
          $("points").value = data.box;       // "1. ...", "2a. ..." / "2b. ..." for a split sentence
          pointsFor = text;
          pstatus.textContent = data.points.length + " key points" +
            (data.numbered ? " (your note is already a numbered list)" : "");
        } catch (e) {
          pstatus.textContent = "Couldn't make key points: " + e.message;
          throw e;
        } finally {
          if (pointsJob && pointsJob.promise === promise) pointsJob = null;
        }
      })();
      pointsJob = { text, promise };
      return promise;
    }

    // Paste (or a file dropped in): straight away. Typing: after a 2 s pause.
    $("ref").addEventListener("paste", () => { pasted = true; });
    $("ref").addEventListener("drop", () => { pasted = true; });
    $("ref").addEventListener("input", () => {
      clearTimeout(pointsTimer);
      pointsTimer = setTimeout(() => makePoints().catch(() => {}), pasted ? 0 : 2000);
      pasted = false;
    });

    async function check() {
      const btn = $("checkBtn"), status = $("status"), error = $("error");
      unlockAudio();
      btn.disabled = true;
      error.textContent = "";
      try {
        // Use the key points if ready, wait if they're being made, make them first if there are none.
        if ($("ref").value.trim() && $("ref").value !== pointsFor) {
          status.textContent = "Preparing key points...";
          await makePoints();
        }
        const reference = $("points").value.trim() || $("ref").value;
        status.textContent = "Running on UNO Q...";
        const r = await fetch("/check", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ reference, explanation: $("exp").value })
        });
        const data = await r.json().catch(() => ({}));
        if (!r.ok || !data.summary) throw new Error(data.error || ("Server error " + r.status));
        showFeedback(data);
        status.textContent = "Done";
        speak();
      } catch (e) {
        error.textContent = "Error: " + e.message;
        status.textContent = "Idle";
      } finally {
        btn.disabled = false;
      }
    }
  </script>
</body>
</html>
"""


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
        page = {"/": HTML, "/led-test": LED_TEST_HTML}.get(self.path)
        if page is None:
            self.send_response(404)
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(page)))
        self.end_headers()
        self.wfile.write(page)

    def do_POST(self):
        if self.path == "/transcribe":
            self.handle_transcribe()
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
            "Mistakes: <one short sentence about anything the student got wrong, or None>\n"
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
                text = ask_llm(prompt, max_tokens=40, temperature=0)   # same answer every time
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

        led("marking", "score ready")
        self.send_json(200, build_feedback(points, covered, mistakes, groups))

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


if __name__ == "__main__":
    threading.Thread(target=preload_stt, daemon=True).start()  # first Record click is then fast
    start_led()
    print("running the server on http://127.0.0.1:8000")
    ThreadingHTTPServer(("127.0.0.1", 8000), Handler).serve_forever()
