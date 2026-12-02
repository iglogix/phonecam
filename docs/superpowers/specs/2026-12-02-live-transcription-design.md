# Live call transcription — design

Date: 2026-12-02. Status: draft for approval (builder check done).

## Intent

During a call, turn what is said into text in real time, so the user can follow
the call as it happens, and so another program on the same computer can read
the text as it is produced (the user's words: "real time transcription and
interpretation", "make sure the text can be fed to another app"). Interpreting
the text is that other program's job.

Recording for later is already covered by `callrec`; this is not a notes tool.

## Goals

- Text of both sides of a call, on screen, within about a second of speech.
- Each line marked **Me** (the user's microphone) or **Them** (everything the
  computer plays).
- A stable, simple way for any local program to receive the text live. The
  expected reader is an AI agent on this computer, most likely Claude Code
  (the user's answer). So the feed must be usable with plain shell tools
  (`tail -f`, `curl -N`), with no client library and no file-name discovery.
- Runs entirely on this computer, on the existing GPU speech recogniser.

## Non-goals

- Translation of any kind (the user: "no need to translate at all").
- Summaries, interpretation or answers: a separate app does that from the feed.
- Telling apart several people on the Them side; they are all "Them".
- Word-by-word text that is revised as people speak (approach 3, below).
- Cloud speech services.
- Transcribing the old-phone browser path's audio: that path has no microphone.

## Anti-goals (a failure even if it technically works)

- Text that falls further and further behind the call. If transcription cannot
  keep up, drop drafts and, as a last resort, skip audio; never let a queue
  grow into delay.
- Invented text during silence or music (a known Whisper habit: "Thank you for
  watching", "Продолжение следует…"). Better to show nothing.
- Slowing or interrupting the webcam stream, which runs in the same program.
- Breaking Open WebUI's voice input, which uses the same speaches container.

## Constraints and facts found

- Speech recogniser: the `speaches` docker container (v0.8.3, the newest
  stable release), model `deepdml/faster-whisper-large-v3-turbo-ct2` on the
  RTX 4070 Ti SUPER. Its OpenAI-style `POST /v1/audio/transcriptions` takes
  about 0.26 s for a 5-second clip (measured 2026-12-02).
- speaches unloads an idle model after 300 s; the first request after that took
  4.7 s. The transcriber must load the model before the call text is needed.
- speaches currently listens only on the docker network `webui-net`
  (`http://speaches:8000`, no host port). The host can reach the container IP,
  but that IP changes when the container is recreated.
- camctl is Python standard library only, and must stay so. The host runs
  Python 3.14, where `audioop` no longer exists; audio maths uses `array`.
- `callrec` already decides which microphone to use (Phone Mic while the phone
  sends it, else a Bluetooth headset, else the system default) and which output
  devices to listen to (all sinks except `phone_mic_feed`). Transcription must
  make the same choice, so the text and the recording hear the same thing.
- The user wears a headset on calls. With open speakers the microphone also
  hears the other side, which would produce duplicate "Me" lines. Accepted as a
  known limit; noted in the README.
- The camctl HTTP server only answers on 127.0.0.1 and rejects foreign `Host`
  and `Origin` headers. Local programs send no `Origin`, so they are allowed.
- The repo is public: no device serials, names or home paths in code or tests.

## Approaches considered

1. **Phrase by phrase, with a growing draft (chosen by the user).** Split each
   side's audio at pauses. While a phrase is in progress, re-transcribe it
   about once a second and publish that as a draft; at the pause, publish the
   final line. Drafts within about 1 s, final lines about 0.5 s after a pause.
   Consumers that want only final lines ignore drafts. Long speech without a
   pause is cut at about 10 s.
2. **speaches' built-in realtime mode.** Less code, but untested here, only
   final phrases, and upstream is rewriting it in work that is not released
   (35 commits after v0.9.0-rc.3, no image). Little control when it misbehaves.
3. **Word-by-word streaming with revisions.** Text appears as words are
   spoken, but shown words get corrected, so every consumer must handle edits.
   Most complex, and only slightly faster than approach 1's drafts.

Cloud services (e.g. Deepgram) were dropped: call audio would leave the
computer, they cost money, and the local GPU is fast enough. Updating speaches
to v0.9.0-rc.3 was considered and skipped: approach 1 needs only the basic
transcription endpoint, and the update risks Open WebUI's setup.

## Design

### Pieces

- `camctl/transcribe.py` (new, standard library only): audio capture, pause
  detection, the per-side worker, the speaches client and the session that
  fans lines out. Kept apart from `camctl.py` so it can be tested alone.
- `camctl.py`: owns one transcription session at a time; new HTTP routes.
- `index.html`: a Live text panel with Start/Stop and the scrolling text.
- `scripts/callrec.sh`: a new `callrec sources` command that prints the
  microphone and the output devices it would record, one per line, so
  transcription reuses its choice instead of duplicating that logic.

### Audio in

For each side, one `ffmpeg` process reads PipeWire through the Pulse API
(as `callrec` does) and writes raw 16 kHz mono signed 16-bit audio to a pipe:

- Me: `ffmpeg -f pulse -i <mic> -ac 1 -ar 16000 -f s16le -`
- Them: every sink's `.monitor`, mixed with `amix` (as `callrec` does), then
  the same output format.

A reader thread per side pulls 20 ms frames from the pipe.

### Pause detection (per side)

Energy-based, in pure Python:

- Frame loudness = RMS of the 20 ms frame.
- A slowly adapting noise floor; a frame is "speech" when it is clearly above
  the floor and above an absolute minimum.
- A phrase starts after about 100 ms of speech (keep about 300 ms of audio
  from before the start, so first syllables are not cut).
- A phrase ends after about 600 ms of non-speech.
- A phrase longer than about 10 s is cut at the quietest 100 ms within its
  last 2 s, and the rest carries on as a new phrase.
- Phrases shorter than about 300 ms of speech are discarded (clicks, coughs).

All thresholds are named constants, tuned on the user's recorded calls in
`~/Recordings/calls` (they hold both sides mixed, enough to tune by ear and
by count of phrases).

### Recognition (per side)

- One worker thread per side, so Me and Them never wait for each other.
- While a phrase is open, every ~1 s send the audio so far (WAV in memory) to
  speaches and publish the result as a draft. Skip a draft if the previous
  request for that side has not returned yet.
- At phrase end, send the whole phrase and publish the final line.
- Request: `model`, `response_format=verbose_json`, `vad_filter=true`,
  `temperature=0`, and `language` when the user has fixed one (see Settings).
- Drop a result when its text is empty, when every segment has a high
  `no_speech_prob`, or when it matches a short list of known silence phrases.
- Falling behind: if a side has more than one final phrase waiting, drafts for
  that side stop until it catches up. If a final phrase has waited more than
  about 5 s, it is dropped and a `gap` event is published, so the text never
  lags the call by more than a few seconds.
- On session start, send a 1-second silent clip to load the model, and report
  "loading" until it returns. During a session, if neither side has sent a
  request for 4 minutes, send the silent clip again so the model stays loaded.

### Speaches address

- Setting `CAMCTL_STT_URL`, default `http://127.0.0.1:8000/v1`, and
  `CAMCTL_STT_MODEL`, default `deepdml/faster-whisper-large-v3-turbo-ct2`.
- On this computer, the speaches container gets a host port bound to
  127.0.0.1 only (`-p 127.0.0.1:8000:8000`). This needs the container
  recreated once (Open WebUI's speech input is down for about a minute) and
  the same flag added to `openwebui_up.sh` in hardware_assist so a rebuild
  keeps it. Open WebUI keeps using `http://speaches:8000` unchanged.

### What it produces

Every published item is one JSON object:

```json
{"type": "line", "id": 17, "speaker": "them", "text": "Can you walk me through it?",
 "start": "2026-12-02T14:03:12.410-05:00", "end": "2026-12-02T14:03:14.020-05:00",
 "lang": "en"}
```

- `type`: `draft` (may change), `line` (final), `gap` (audio skipped),
  `status` (session started, stopped, loading, error).
- A draft and its final line share the same `id`; the final line replaces it.
  A phrase that turns out empty ends with `{"type": "drop", "id": …}` so a
  shown draft can be removed.
- `start`/`end` are wall-clock times of the phrase, so lines from both sides
  can be put in order.
- Every event also carries `session` (the session's start time and name, e.g.
  `2026-12-02_140300_call`), so a program that stays connected across calls
  never mixes ids from two sessions. (Builder-check item; my call.)

Three ways to get it:

1. **Live feed:** `GET /api/transcript/stream`, Server-Sent Events, one
   `data:` JSON object per event, each with an SSE `id:`. On connect it first
   sends the current session's final lines, then live events; a client that
   reconnects with `Last-Event-ID` gets only what it missed. The connection
   stays open across sessions (idle between calls, with a comment line every
   15 s to keep it alive). (Resume and keep-alive: builder-check item; my call.) Example:
   `curl -N http://127.0.0.1:8787/api/transcript/stream`.
2. **Current session:** `GET /api/transcript` returns `{"session": {...},
   "lines": [...]}` with final lines only.
3. **Files**, for programs that prefer files: per session, in the recordings
   folder (`CALLREC_DIR`, default `~/Recordings/calls`):
   `<YYYY-MM-DD_HHMMSS>_<name>.transcript.jsonl` (final lines and gaps, one
   JSON object per line, flushed per line, so `tail -f` works) and a matching
   `.transcript.txt` in readable form (`14:03:12  Them  Can you walk…`).
   Two fixed names always point at the running (or last) session, so an
   agent needs no discovery: `current.transcript.jsonl` and
   `current.transcript.txt` in the same folder (symlinks, replaced at each
   session start). (My call, for agent readers.)

The README gets a short "For other programs and AI agents" section: the event
format, the three ways in, and ready commands such as
`tail -n +1 -f ~/Recordings/calls/current.transcript.txt` and
`curl -sN http://127.0.0.1:8787/api/transcript/stream`.

Only local programs are supported readers: the server stays on 127.0.0.1 with
its Host/Origin checks unchanged, so web pages on other origins and docker
containers cannot read the feed (out of scope; the user expects a local AI
agent).

### Control

- `POST /api/transcript` with `{"action": "start", "name": "...",
  "language": "auto"}` or `{"action": "stop"}`.
- Independent of the recorder: either can run without the other. Starting one
  does not start the other (a later convenience could link them).
- Devices follow the call, not the moment of Start (builder-check item; my
  call): every 3 s the session re-runs `callrec sources`, and when a side's
  answer changes (a Bluetooth headset switching into call mode, Phone Mic
  starting or stopping, a new output device) that side's capture restarts on
  the new devices and a `status` event says so. A recording already running
  keeps its own devices; text and recording can then differ, which is accepted
  because following the call is the point here.
- If an audio process dies mid-session (device unplugged, PipeWire restart),
  the session restarts that side's capture within a few seconds and publishes
  a `status` event, following the webcam's restart-until-Stop behaviour.
- If a side has delivered no sound above the noise floor for 60 s while the
  other side has, the page shows a warning ("No sound from your microphone for
  a minute: muted?"), as a `status` event.
- `state()` gains `transcript: {running, started, name, language, error,
  loading}` so the page shows it.

### Settings on the page

- Language: Auto (default), or a fixed language from a short list
  (English, Russian, …). Auto detects per phrase; short phrases can be
  misdetected, which a fixed language avoids.
- Name, as for recordings (used in the file names).

### Page

A Live text panel on the camctl page, below the recorder:

```
Live text   [Start]  Language: [Auto v]          ● live · loading model…
---------------------------------------------------------------------
14:03:12  Them  Can you walk me through the last project?
14:03:19  Me    Yes, of course, it was a migration from…
14:03:24  Them  and how long did it…                      (grey: draft)
```

Newest at the bottom, auto-scroll unless the user has scrolled up. The page
reads the same live feed as other programs.

### Privacy and safety

- Audio and text never leave the computer.
- The README's recording-consent note is extended to live transcription.
- The live feed is reachable by any program on this computer (and, while an
  old phone streams, by apps on that phone through `adb reverse`, as the rest
  of the API already is). Same note as the README's existing security section.

### Tests (written first)

Unit:
- Pause detection on synthetic audio: silence, tone bursts of given lengths,
  long continuous tone (forced cut), short click (discarded), pre-roll kept.
- Result filtering: empty text, high `no_speech_prob`, silence phrases.
- Event formatting and the JSONL/TXT file writers.
- Backpressure: a slow fake recogniser makes drafts stop, then old finals drop
  with a `gap`, and nothing queues without bound.

Integration (real wiring, outer I/O faked):
- A fake speaches HTTP server on a real socket (answers with set text, and can
  be slow or fail) and fake audio sources that feed PCM bytes in place of
  ffmpeg.
- Through the real camctl HTTP server: start a session, read the SSE stream,
  see drafts then final lines for both sides in order; files written; stop.
- A capture process dying is restarted; speaches down gives a readable error.
- Everything run twice, in a memory-capped cgroup, as with the existing tests.

Manual check on the real machine: a short test call (or playing a recorded
call through the speakers' monitor while speaking into the headset).

## Left to the builder

- Exact pause thresholds and the hallucination phrase list, tuned on real
  recordings.
- Thread and class structure inside `transcribe.py`.
- How the page renders drafts (colour, replacement) within the existing style.
- The list of languages offered beyond Auto, English and Russian.
