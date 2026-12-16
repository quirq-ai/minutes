# Minutes

**Records your meetings and writes down what was said, on your own computer. By [quirq](https://quirq.ai).**

Minutes records calls, screen workflows, voice notes and camera video, then turns the speech into a transcript. It runs in your browser, but there is no account and no cloud: the page only talks to a small program on the same machine, and the speech model runs there too.

![A recording in Minutes, with its waveform, notes and transcript](docs/recording.png)

- **Keeps you and the other side apart.** Each is recorded on its own track, so the transcript knows who spoke.
- **Doesn't lose recordings.** Sound and picture are saved every second, and survive a closed tab, a crash or a lost connection.
- **Transcripts in many languages**, with search across all of them. Click a line to hear it.
- **Ordinary files.** Everything is in one folder you can back up, move or open in other apps.
- **Windows, Mac or a server**, from the same code.

## Start it

You need Chrome or Edge, and [Python 3.14](https://www.python.org/downloads/release/python-31411/). Versions 3.11 to 3.13 work too; on 3.15 Minutes records, but can't transcribe yet. [Download this repository](https://github.com/quirq-ai/minutes/archive/refs/heads/main.zip) and unpack it, or clone it. Then:

- **Windows:** double-click `Minutes.cmd`
- **Mac:** run `bash Minutes.command` in Terminal from this folder

The first start sets itself up, which takes a few minutes. After that Minutes opens at <http://localhost:8710>. Keep its window open while you use it. To get it as its own app window, choose *Install Minutes* in the browser's address bar.

## Record

| | What it records |
|---|---|
| **Call** | Your microphone and the computer's sound, kept as separate tracks |
| **Screen** | Your screen, your microphone and the computer's sound. *Stop sharing* also saves it |
| **Voice** | Your microphone |
| **Camera** | Your camera and microphone |

**For calls, turn on the audio switch in the browser's share dialog.** Without it only your side is recorded; Minutes warns you and lets you share again.

| Your call is in | Pick in the dialog |
|---|---|
| Zoom, Teams or another app, on Windows | Entire Screen, with system audio on |
| Zoom, Teams or another app, on a Mac | Entire Screen, with system audio on (recent Chrome, macOS 14.2 or later) |
| A browser tab, on either | That tab, with tab audio on |

Headphones give the cleanest separation between you and the other side. Muting yourself in the call does not mute Minutes; use *Mute* in Minutes for that. Let people know when you record them.

You can also add existing audio or video files with the button or by dropping them on the page.

## Transcripts

Choose **Transcribe** on a recording. The first time, Minutes downloads a speech model from Hugging Face; nothing of yours is sent. From then on new recordings are transcribed by themselves, unless you turn that off under *Options*.

| Speech model | Download | Memory | An hour-long call takes about |
|---|---|---|---|
| **Best** (Whisper large-v3-turbo) | 1.6 GB | 2 GB | 1 minute on an RTX 4090, 20 minutes on 8 threads of a fast desktop processor |
| **Light** (Whisper small) | 0.5 GB | 1 GB | 9 minutes, even on a single fast core |

- Minutes picks *Best* on a computer with six or more processor threads, and *Light* on smaller ones and on servers. Change it under *Options*.
- *Light* is good at English but clearly weaker in some other languages, Hindi among them.
- The language is detected. If it guesses wrong, set it under *Options*, or for one recording with *Transcribe again*.
- In calls and screen recordings, lines are marked *You* and *Other side* or *Computer*. Several people on the other side are not told apart.
- On your own computer, transcribing waits while anything is being recorded, so it can't disturb a recording.
- Transcripts contain mistakes, above all in names and when people talk over each other. Check the recording before you rely on one.

**NVIDIA cards on Windows or Linux:** add the library they need, about 0.6 GB, and Minutes uses the card whenever 3 GB of its memory is free:

```
.venv\Scripts\python -m pip install nvidia-cublas-cu12
```

**Hindi and English mixed:** [Whisper-Hindi2Hinglish-Apex](https://huggingface.co/Oriserve/Whisper-Hindi2Hinglish-Apex) writes both in Roman letters. Convert it once, and it appears in the list of models:

```
pip install ctranslate2 transformers torch
ct2-transformers-converter --model Oriserve/Whisper-Hindi2Hinglish-Apex --quantization float16 --output_dir data/models/hinglish --copy_files tokenizer.json preprocessor_config.json
```

## Compress a video

Choose **Compress** on a recording with video. It takes up much less space afterwards, and looks and sounds nearly the same.

| | Before | After | Took |
|---|---|---|---|
| A 98-minute recording of a screen, with a call | 570 MB | 134 MB | 3 minutes on a fast desktop |

- Recordings of screens shrink most, usually to about a quarter. Camera video and added files shrink less.
- **The original is replaced and can't be brought back.** Download it first if you want to keep it. It's only removed once the smaller version has been read back from start to end. If something goes wrong, or little would be saved, the recording stays as it was.
- Notes and transcript stay. You can still transcribe it again, or convert it to MP4.
- Videos larger than 2560 pixels, such as 4K, are made that size.
- On your own computer it waits while anything is being recorded.
- The result is AV1 video, which Chrome and Edge play on any computer. Safari only plays it on newer Macs and iPhones. Convert it to MP4 for those.

## What happens to your recordings

- Sound and picture are written to disk every second while you record.
- If the tab or browser closes, what was recorded is saved anyway, within about three minutes.
- If Minutes itself stops, the open tab holds the recording. Start Minutes again and it carries on.
- The computer is kept from going to sleep by itself while recording.

Everything is in the `data` folder, one folder per recording, as ordinary files:

| File | |
|---|---|
| `media.m4a` / `media.webm` | The recording (added files keep their own format) |
| `tracks.webm` | Calls and screens: left is you, right is the computer |
| `transcript.txt` / `transcript.json` | The transcript, for reading and for other programs |
| `share.mp4` | Appears if you choose *Convert to MP4* |
| `compressed.webm` / `compressed-tracks.webm` | Take the place of the recording and its tracks if you choose *Compress* |
| `meta.json` | Title, date and notes |

To keep recordings elsewhere, set `MINUTES_DATA` to a folder, or start with `--data <folder>`. Back up or move that folder and you have everything. Speech models go in its `models` folder, or wherever `MINUTES_MODELS` points.

## On a server

The `Dockerfile` runs Minutes for use from anywhere, by as many people as you like. Each signs in with [Clerk](https://clerk.com) and has their own recordings, notes and transcripts. These are stored on the server, not on your computer, and the two libraries stay separate.

| Setting | |
|---|---|
| `CLERK_PUBLISHABLE_KEY`, `CLERK_SECRET_KEY` | From the API keys page in Clerk. Until both are set, nothing opens |
| `MINUTES_OWNER` | Your email address. You get no storage limit, and any recordings from before there were accounts |
| `MINUTES_PERSON_GB` | How much everyone else can store, 2 GB unless you say otherwise |
| `MINUTES_MODEL` | `small` unless you choose `turbo` |

- Mount a disk at `/data`, or recordings are lost with the container.
- It listens on port 3000, `/healthz` says whether it's up, and it needs HTTPS in front: browsers only record on secure pages.
- One processor core and 2 GB of memory are enough for recording and the *Light* speech model.

**Who can sign up** is decided in Clerk, and by default that's anyone. To keep it to people you know, turn on an allowlist or invitations there. Part of the disk is always kept free for you, people take turns with saving, transcribing and compressing, and recordings over four hours aren't transcribed. On one core, compressing takes about half as long as the recording, and it gives up after three hours.

**Clerk's test keys** work at any address but are limited to 100 people. Its live keys need a domain of your own. You can start with test keys and switch later: people are recognised by their verified email address and keep their recordings.

**What people can see:** nobody can open someone else's recordings through Minutes, you included. But they're ordinary files on your server's disk, so you can read them there. Tell the people who use it.

How long people stay signed in is set in Clerk, a week by default. Signing someone out or banning them there takes effect within five minutes. If Clerk can't be reached, people who are already signed in carry on.

While you record, pieces are sent every second. If the connection drops, the server restarts or you're signed out, the open tab keeps the recording and sends the rest afterwards. Phones can record voice and camera, but not calls or screens.

On [XO Launchpad](https://app.xo.builders), build with `docker build --platform linux/amd64` and push to the app's repository as `latest`, which also deploys it.

## For developers

Python with Starlette and PyAV, and plain JavaScript with no build step.

| | |
|---|---|
| `minutes/web/recorder.js` | Captures in the browser and sends pieces every second |
| `minutes/store.py` | Writes them to disk |
| `minutes/media.py` | Turns a capture into finished files, converts and compresses them, in its own process |
| `minutes/listen.py` | Turns speech into text, in its own process |
| `minutes/transcripts.py` | Speech models, and the queue of recordings to transcribe |
| `minutes/access.py`, `minutes/accounts.py` | Decide who gets in. The second is only for servers, and talks to Clerk |

Run the tests inside the environment with `python -m unittest`. Those for signing in also need `requirements-server.txt`. `MINUTES_SPEECH=1 python -m unittest tests.test_speech` also tries the real speech model.

## Licence

[MIT](LICENSE). The quirq name and wordmark are not covered by it; see [third-party notices](THIRD_PARTY_NOTICES.md) for the font, libraries and speech models.
