# Pocket Professor

Pocket Professor is a study buddy that checks whether you really understand a topic. You paste
or load your notes (.pptx, .docx, .pdf, .txt or .md), then explain the topic in your own words,
typed or spoken. A small AI model running on an Arduino UNO Q marks your explanation against
the key points in your notes. You get a score out of 10 and short, coach-style spoken feedback:
what you explained well, anything to correct, and what to add next time. The board's LED
matrix shows a face that reacts while it listens, thinks, marks and speaks.

## What runs where

| Part | Runs on |
|---|---|
| Marking (Llama 3.2 3B in `llama-server`) | Arduino UNO Q, Linux side |
| LED face (`led_states/led_states.ino`, flashed to the microcontroller) | Arduino UNO Q, microcontroller |
| LED helper (`led_states/led_helper.py`: turns HTTP into LED states) | Arduino UNO Q, Linux side |
| Web page and server (`poc_server.py`, `poc.html`) | Laptop |
| Speech-to-text (Whisper, `stt.py`) | Laptop |
| Voice (ElevenLabs, with the browser's own voice as a fallback) | Laptop / browser |
| Reading uploaded files (`notes.py`) | Laptop |

The laptop talks to the board over USB using `adb`.

## How to run it

### 1. Start the model on the board

Open a shell on the board (`adb shell`) and start llama-server with the Llama 3.2 3B Q4_0 model.
Use the path to the `.gguf` file on your board:

```sh
llama-server -m Llama-3.2-3B-Instruct-Q4_0.gguf -c 2048 --host 127.0.0.1 --port 8080 --jinja
```

### 2. Start the LED helper on the board

The sketch in `led_states/` must already be flashed to the board, and `led_helper.py` copied to
`~/led_states/`. In a second board shell:

```sh
sudo usermod -aG arduino-router arduino     # only once; log out and back in afterwards
python3 ~/led_states/led_helper.py
```

### 3. Forward the ports to the laptop

On the laptop:

```sh
adb forward tcp:8080 tcp:8080    # llama-server
adb forward tcp:8090 tcp:8090    # LED helper (poc_server.py also does this at startup)
```

### 4. Start the web server on the laptop

```sh
pip install -r requirements.txt
python poc_server.py
```

For the ElevenLabs voice, put your key in a `.env` file next to `poc_server.py`:

```
API_KEY=your-elevenlabs-key
```

Without a key, the browser's own voice is used. `.env` is ignored by git, so the key is never
committed.

### 5. Open the page

Go to <http://127.0.0.1:8000>. The status line at the top shows whether the board, the model
and the voice are connected. `http://127.0.0.1:8000/led-test` lets you try each LED face state.

### Using it from your phone

The phone must be on the same Wi-Fi as the laptop, or the laptop on the phone's hotspot.

```sh
python poc_server.py --phone
```

This listens on the network (`HOST=0.0.0.0`) and adds https on port 8443 with a self-signed
certificate (`HTTPS=1`). Phone browsers only allow the microphone over https. The terminal and the page
(under "Open on your phone") show the address, for example `https://192.168.1.20:8443`, and a QR code.
The laptop keeps using `http://127.0.0.1:8000`.

The certificate is made once in `cert/`, which git ignores, and is remade if the laptop's IP changes.
The first time, the phone warns that the connection isn't private. Accept it once: in Chrome,
tap **Advanced**, then **Proceed to …**; in Safari, tap **Show Details**, then **visit this website**.
You can also set the options separately: `HOST`, `PORT`, `HTTPS`, `HTTPS_PORT`.

## Files

- `poc_server.py`: the laptop web server. It does marking (via llama-server on the board),
  speech-to-text, voice, file upload and LED states.
- `poc.html`: the web page.
- `notes.py`: reads .pptx, .docx, .pdf, .txt and .md files and trims long notes.
- `stt.py`: Whisper speech-to-text.
- `led_states/`: the LED face sketch and the board-side LED helper.
- `legacy/`: the earlier version, where everything (web page, server and model) ran on the
  board. Run it on the board with `python3 legacy/server.py`. The current app doesn't use it.
