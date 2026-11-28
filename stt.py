import numpy as np
import pygame
import sounddevice as sd
from faster_whisper import WhisperModel

SAMPLE_RATE = 16000        # Whisper expects 16 kHz
BLOCK = 1600               # 0.1 s of audio per read
THRESHOLD = 0.01           # volume counted as speech (tune this)
SILENCE_BLOCKS = 12        # 1.2 s of quiet means the person finished
MAX_WAIT_BLOCKS = 100      # give up after 10 s if nobody speaks
MAX_SPEECH_BLOCKS = 300    # stop after 30 s of speech

_model = None

def listen_for(seconds=10):
    """Record for a fixed number of seconds and return the text."""
    print(f"Recording for {seconds} seconds...")
    audio = sd.rec(int(seconds * SAMPLE_RATE), samplerate=SAMPLE_RATE,
                   channels=1, dtype="float32")
    sd.wait()                      # wait until the recording finishes
    audio = audio.flatten()
    segments, _ = _get_model().transcribe(audio, language="en", vad_filter=True)
    return " ".join(s.text.strip() for s in segments).strip()

def listen_push_to_talk():
    """Open a small window. Hold SPACE to record, release to transcribe."""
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
    if _model is None:
        _model = WhisperModel("base", device="cpu", compute_type="int8")
    return _model


def record_until_silence():
    """Record from the mic until the person stops talking. Returns audio, or None."""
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