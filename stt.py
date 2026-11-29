import io
import threading

import numpy as np
from faster_whisper import WhisperModel

# pygame and sounddevice are imported inside the functions that record from the
# local mic, so poc_server.py can use transcribe_bytes() without them installed.

SAMPLE_RATE = 16000        # Whisper expects 16 kHz
BLOCK = 1600               # 0.1 s of audio per read
THRESHOLD = 0.01           # volume counted as speech (tune this)
SILENCE_BLOCKS = 12        # 1.2 s of quiet means the person finished
MAX_WAIT_BLOCKS = 100      # give up after 10 s if nobody speaks
MAX_SPEECH_BLOCKS = 300    # stop after 30 s of speech

SILENT_PEAK = 0.01         # loudest sample below this = the mic recorded silence

_model = None
_model_lock = threading.Lock()

def listen_for(seconds=10):
    """Record for a fixed number of seconds and return the text."""
    import sounddevice as sd
    print(f"Recording for {seconds} seconds...")
    audio = sd.rec(int(seconds * SAMPLE_RATE), samplerate=SAMPLE_RATE,
                   channels=1, dtype="float32")
    sd.wait()                      # wait until the recording finishes
    audio = audio.flatten()
    segments, _ = _get_model().transcribe(audio, language="en", vad_filter=True)
    return " ".join(s.text.strip() for s in segments).strip()

def listen_push_to_talk():
    """Open a small window. Hold SPACE to record, release to transcribe."""
    import pygame
    import sounddevice as sd
    pygame.init()
    screen = pygame.display.set_mode((420, 140))
    pygame.display.set_caption("Hold SPACE to talk")
    font = pygame.font.Font(None, 36)

    chunks = []
    recording = False

    def callback(indata, frames, time_info, status):
        if recording:                       # only keep audio while space is held
            chunks.append(indata.copy().flatten())

    done = False
    with sd.InputStream(samplerate=SAMPLE_RATE, channels=1,
                        dtype="float32", callback=callback):
        while not done:
            for event in pygame.event.get():
                if event.type == pygame.QUIT:
                    pygame.quit()
                    return ""
                if event.type == pygame.KEYDOWN and event.key == pygame.K_SPACE:
                    chunks.clear()
                    recording = True
                if event.type == pygame.KEYUP and event.key == pygame.K_SPACE and recording:
                    recording = False
                    done = True

            screen.fill((180, 40, 40) if recording else (40, 40, 40))
            label = "Listening..." if recording else "Hold SPACE to talk"
            screen.blit(font.render(label, True, (255, 255, 255)), (80, 55))
            pygame.display.flip()
            pygame.time.wait(20)

    pygame.quit()

    if not chunks:
        return ""
    audio = np.concatenate(chunks)
    if len(audio) < SAMPLE_RATE * 0.3:      # ignore taps shorter than 0.3 s
        return ""

    segments, _ = _get_model().transcribe(audio, language="en", vad_filter=True)
    return " ".join(s.text.strip() for s in segments).strip()

def _get_model():
    """Load Whisper once, the first time it's needed."""
    global _model
    with _model_lock:              # the web server can call this from several threads
        if _model is None:
            _model = WhisperModel("base", device="cpu", compute_type="int8")
    return _model


def decode_audio(data):
    """Recorded file bytes (webm/ogg/mp3/wav) -> 16 kHz mono float32, as Whisper expects.
    Done here because faster-whisper's own decoder breaks with newer versions of `av`."""
    import av
    resampler = av.AudioResampler(format="s16", layout="mono", rate=SAMPLE_RATE)
    chunks = []
    with av.open(io.BytesIO(data)) as container:
        for frame in container.decode(audio=0):
            chunks.extend(f.to_ndarray() for f in resampler.resample(frame))
    chunks.extend(f.to_ndarray() for f in resampler.resample(None))
    if not chunks:
        raise ValueError("recording is empty")
    return np.concatenate(chunks, axis=1).flatten().astype(np.float32) / 32768.0


def transcribe_bytes(data, log=print):
    """Transcribe a recording sent from the browser.
    Returns (text, info) where info has the duration and volume, for debugging."""
    audio = decode_audio(data)
    info = {
        "seconds": round(len(audio) / SAMPLE_RATE, 2),
        "peak": round(float(np.abs(audio).max()), 4) if len(audio) else 0.0,   # 1.0 = full scale
        "rms": round(float(np.sqrt(np.mean(audio ** 2))), 4) if len(audio) else 0.0,
    }
    log(f"[stt] decoded {info['seconds']} s of audio, peak volume {info['peak']}, average {info['rms']}")

    text = ""
    for vad in (True, False):                  # the silence filter can cut quiet speech, so retry without it
        if not vad and info["peak"] < SILENT_PEAK:
            log("[stt] recording is silent, so not retrying without the filter (Whisper would invent words)")
            break
        segments, _ = _get_model().transcribe(audio, language="en", vad_filter=vad)
        segments = list(segments)              # transcription happens while iterating
        log(f"[stt] whisper (vad_filter={vad}): {len(segments)} segment(s)")
        kept = []
        for s in segments:
            guess = not vad and s.no_speech_prob > 0.6     # Whisper thinks this part isn't speech
            log(f"[stt]   {s.start:.1f}-{s.end:.1f}s  no_speech={s.no_speech_prob:.2f}  "
                f"avg_logprob={s.avg_logprob:.2f}  text={s.text!r}" + ("  (dropped: not speech)" if guess else ""))
            if not guess:
                kept.append(s.text.strip())
        text = " ".join(kept).strip()
        info["vad_filter"] = vad
        if text:
            break
    return text, info


def record_until_silence():
    """Record from the mic until the person stops talking. Returns audio, or None."""
    import sounddevice as sd
    chunks = []
    quiet = 0
    waiting = 0
    started = False

    with sd.InputStream(samplerate=SAMPLE_RATE, channels=1, dtype="float32") as stream:
        while True:
            block, _ = stream.read(BLOCK)
            block = block.flatten()
            loud = np.abs(block).mean() > THRESHOLD

            if loud:
                started = True
                quiet = 0
            elif started:
                quiet += 1
            else:
                waiting += 1
                if waiting >= MAX_WAIT_BLOCKS:
                    return None            # nobody spoke

            if started:
                chunks.append(block)
                if quiet >= SILENCE_BLOCKS or len(chunks) >= MAX_SPEECH_BLOCKS:
                    break

    return np.concatenate(chunks)


def listen():
    """Record one spoken turn and return it as text ('' if nothing heard)."""
    audio = record_until_silence()
    if audio is None:
        return ""
    segments, _ = _get_model().transcribe(audio, language="en", vad_filter=True)
    return " ".join(s.text.strip() for s in segments).strip()

if __name__ == "__main__":
    print("Loading model...")
    _get_model()
    print("Click the window, then hold SPACE and speak.")
    print("You said:", listen_push_to_talk())