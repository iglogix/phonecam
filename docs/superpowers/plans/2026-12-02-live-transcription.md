# Live Call Transcription Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Live text of both sides of a call (Me = microphone, Them = everything the computer plays), shown on the camctl page and streamed to local programs (AI agents) as SSE and as files.

**Architecture:** A new standard-library module `camctl/transcribe.py` captures each side with `ffmpeg -f pulse`, splits it into phrases at pauses, sends drafts and final phrases to the local speaches server (OpenAI-style `/v1/audio/transcriptions`), and publishes events to a hub. `camctl.py` owns one session at a time and serves the hub over HTTP; `index.html` shows it.

**Tech Stack:** Python 3.10+ standard library only (no `audioop`: gone in 3.13), ffmpeg, PipeWire (Pulse API), speaches v0.8.3 with `deepdml/faster-whisper-large-v3-turbo-ct2`, unittest.

**Spec:** `docs/superpowers/specs/2026-12-02-live-transcription-design.md`

## Global Constraints

- Standard library only, Python 3.10+ (CI runs 3.10/3.12/3.13; host runs 3.14). Audio maths with `array("h")`, WAV with `wave`.
- Audio format everywhere: 16 kHz, mono, signed 16-bit little-endian; frames of 20 ms (640 bytes).
- Settings: `CAMCTL_STT_URL` default `http://127.0.0.1:8000/v1`; `CAMCTL_STT_MODEL` default `deepdml/faster-whisper-large-v3-turbo-ct2`.
- Speakers are exactly `"me"` and `"them"`. Event `type` is one of `draft`, `line`, `drop`, `gap`, `status`.
- Every event carries `session` (e.g. `2026-12-02_140300_call`); phrase `id` counts per session; `start`/`end` are ISO 8601 wall-clock with UTC offset and milliseconds.
- Files go in the recordings folder (`CALLREC_DIR`, default `~/Recordings/calls`): `<YYYY-MM-DD_HHMMSS>_<name>.transcript.jsonl` and `.transcript.txt`, plus symlinks `current.transcript.jsonl` / `current.transcript.txt`. Default name `call`.
- Text never leaves the computer; the server stays on 127.0.0.1 with Host/Origin checks unchanged.
- The repo is public: no real device serials, names or home paths in code or tests.
- Tests run twice, capped: `cd camctl && systemd-run --user --scope -q -p MemoryMax=2G -p MemorySwapMax=0 -- timeout 120 python3 -m unittest discover -s tests` (below: "run the suite").
- Commit as the repo's configured noreply identity; end messages with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Do not push until Task 9.

Timing constants (module level in `transcribe.py`, names fixed, values from the spec, tunable in Task 2):
`FRAME_MS=20`, `START_SPEECH_MS=100`, `PREROLL_MS=300`, `END_SILENCE_MS=600`, `MAX_PHRASE_S=10`, `CUT_SEARCH_S=2`, `CUT_WINDOW_MS=100`, `MIN_SPEECH_MS=300`, `DRAFT_EVERY_S=1.0`, `FINAL_MAX_WAIT_S=5`, `SOURCES_EVERY_S=3`, `KEEPWARM_S=240`, `SILENT_SIDE_WARN_S=60`, `REPLAY_EVENTS=2000`, `SSE_KEEPALIVE_S=15`.

## Review Focus

1. speaches down or still loading at Start: the page and feed show a readable `status` ("loading model…", "speech recogniser unreachable"), the session keeps retrying, nothing crashes. Test in Task 6.
2. Stop while a request is in flight: no `draft`/`line` after the `stopped` status, files closed, no thread left running. Test in Task 6.
3. A feed client that disconnects mid-stream, with a second client still connected: the server thread for the first ends, the second keeps receiving. Test in Task 7.
4. A capture that ends (ffmpeg dies, EOF) mid-phrase: the partial phrase is finalised, the side restarts on the next tick, a `status` says so. Test in Task 6.
5. Bad input to `POST /api/transcript`: unknown language → 400; name with path characters → sanitised like recordings (`etc_pass_wd`). Test in Task 7.

---

### Task 1: `callrec sources`

**Files:**
- Modify: `scripts/callrec.sh` (new `sources` command; `start` uses the same lists)
- Test: `camctl/tests/test_callrec_sources.py`

**Interfaces:**
- Produces: `callrec sources` prints one line per source, tab-separated: `mic\t<ffmpeg pulse source>` (exactly one) then `output\t<sink>.monitor` (one per sink, `phone_mic_feed` excluded). Exit 1 with a message if no sinks.

- [ ] **Step 1: Write the failing test.** Run the real script with a temp dir first on `PATH` holding fake `pw-dump` (prints a fixed JSON list), `pgrep` (exit 1), `wpctl` (prints a description). Cases:
  - `test_bluetooth_mic_and_two_sinks`: nodes `bluez_input.X` (Audio/Source), `alsa_output.A`, `bluez_output.B`, `phone_mic_feed` (Audio/Sink) → stdout lines exactly `["mic\tbluez_input.X", "output\talsa_output.A.monitor", "output\tbluez_output.B.monitor"]`.
  - `test_default_mic_when_no_headset` → first line `mic\t@DEFAULT_SOURCE@`.
  - `test_env_override`: `CALLREC_MIC=foo` → `mic\tfoo`.
  - `test_no_sinks_fails`: exit code 1.
- [ ] **Step 2:** Run the suite; the four tests fail (unknown command).
- [ ] **Step 3:** Add `sources)` to the command `case`, reusing `pick_mic` and the sink list that `start` builds (move that list into a `sinks()` function used by both).
- [ ] **Step 4:** Run the suite twice; all pass. `bash -n scripts/callrec.sh`.
- [ ] **Step 5:** Commit `feat(callrec): add 'sources' to print the devices it records`.

### Task 2: Phrase detection

**Files:**
- Create: `camctl/transcribe.py`
- Test: `camctl/tests/test_transcribe.py`

**Interfaces:**
- Produces:
  - `frame_rms(frame: bytes) -> float`
  - `Phrase = namedtuple("Phrase", "kind pcm start_s end_s")`; `kind` is `"draft"` or `"final"`; times are seconds of audio since the detector started (sample-count based, not wall clock).
  - `class PhraseDetector: push(frame: bytes) -> list[Phrase]`; `flush() -> list[Phrase]` (finalise an open phrase, used at EOF/stop); property `last_voice_s: float | None`.

Rules (spec): speech = RMS clearly above an adaptive noise floor and above an absolute minimum; open after `START_SPEECH_MS` of speech, keeping `PREROLL_MS` before; close after `END_SILENCE_MS` of non-speech; force a cut at `MAX_PHRASE_S` at the quietest `CUT_WINDOW_MS` window in the last `CUT_SEARCH_S`, remainder continues as a new phrase; discard phrases with less than `MIN_SPEECH_MS` of speech (no `draft` was emitted for them either, since the first draft waits `DRAFT_EVERY_S`); a `draft` with all audio so far every `DRAFT_EVERY_S` of open phrase.

- [ ] **Step 1: Write the failing tests** with a synthetic signal helper `tone(seconds, amp)` / `silence(seconds, amp=30)` (sine at 440 Hz, cut into 640-byte frames):
  - `test_silence_gives_nothing`: 5 s silence → no phrases.
  - `test_one_phrase`: 1 s silence, 2 s tone, 1 s silence → exactly one `final`; `start_s` ≈ 1.0 − 0.3 (±0.05), `end_s` ≈ 3.0 + 0.6 (±0.05); `len(pcm)` matches `end_s − start_s`.
  - `test_drafts_while_speaking`: 3.5 s tone then silence → `draft`s at ~1, 2, 3 s of phrase, each a prefix of the final pcm.
  - `test_click_discarded`: 1 s silence, 0.1 s tone, 2 s silence → nothing.
  - `test_short_gap_does_not_split`: 1 s tone, 0.3 s silence, 1 s tone → one `final`.
  - `test_long_speech_is_cut`: 25 s tone with a 150 ms dip at 9.0 s and at 18.5 s → three finals, the first ending within the dip (8.9–9.2 s), none longer than `MAX_PHRASE_S`, pcm contiguous across finals.
  - `test_flush_finalises_open_phrase`: 2 s tone, no silence, `flush()` → one `final`.
  - `test_noise_floor_adapts`: 3 s of steady noise at amp 800, then tone at 6000 → one phrase starting at the tone, not at the noise.
  - `test_last_voice_s`: `None` on silence; ≈ end of tone after a phrase.
- [ ] **Step 2:** Run the suite; new tests fail (no module).
- [ ] **Step 3:** Implement in `transcribe.py`. Noise floor: exponential average of non-speech frame RMS (fast down, slow up); speech when `rms > max(ABS_MIN_RMS, floor * SPEECH_RATIO)`; start with `ABS_MIN_RMS=300`, `SPEECH_RATIO=3.0` (constants).
- [ ] **Step 4:** Run the suite twice; pass.
- [ ] **Step 5: Tune on real audio.** In the scratchpad, decode one recording from `~/Recordings/calls` (`ffmpeg -i X.mp3 -ac 1 -ar 16000 -f s16le -`), push it through `PhraseDetector`, print phrase count, lengths and how many were forced cuts. Expected: phrases mostly 1–10 s, few forced cuts, no phrases in music/silence stretches. Adjust only `ABS_MIN_RMS`, `SPEECH_RATIO`, `END_SILENCE_MS`; re-run the suite. Record the chosen values and the recording length/phrase count in the commit message (no file names: they contain people's names).
- [ ] **Step 6:** Commit `feat(transcribe): phrase detection by pauses`.

### Task 3: Speech recogniser client

**Files:**
- Modify: `camctl/transcribe.py`
- Test: `camctl/tests/test_transcribe.py`

**Interfaces:**
- Produces:
  - `wav_bytes(pcm: bytes) -> bytes`
  - `class SttError(Exception)`
  - `class SttClient(base_url: str, model: str, timeout: float = 15)`: `transcribe(pcm: bytes, language: str | None) -> dict` (the `verbose_json` body); `warm() -> None` (transcribes 1 s of silence). Raises `SttError` with a readable message on connection error, timeout or non-200.
  - `clean_text(result: dict) -> str | None`: the text to publish, or `None` when empty, when every segment has `no_speech_prob > NO_SPEECH_MAX` (0.6), or when the stripped, lower-cased text is in `SILENCE_PHRASES` (a small set, English and Russian, builder's list).
- Request: multipart form, fields `file` (`audio.wav`, `audio/wav`), `model`, `response_format=verbose_json`, `vad_filter=true`, `temperature=0`, `language` only when not `None`.

- [ ] **Step 1: Write the failing tests.** `FakeSpeaches`: a `ThreadingHTTPServer` on port 0 in the test file that records each request's parsed form fields and answers with a queued JSON body, an optional delay, or a status code.
  - `test_wav_bytes_header`: `wave` reads it back as 1 channel, 2 bytes, 16000 Hz, same frames.
  - `test_transcribe_sends_form`: fields `model`, `response_format`, `vad_filter`, `temperature` as above; `language` absent for `None`, `"ru"` when given; file decodes as WAV.
  - `test_transcribe_returns_json`.
  - `test_server_down` → `SttError` (port of a closed socket); `test_http_500` → `SttError` naming the status; `test_timeout` → `SttError` (delay > timeout 0.5).
  - `test_clean_text`: empty → `None`; `{"text": " Hi ", "segments": [{"no_speech_prob": 0.1}]}` → `"Hi"`; all segments 0.9 → `None`; `"Thank you for watching."` → `None`; `"Продолжение следует..."` → `None`.
- [ ] **Step 2:** Run; fail.
- [ ] **Step 3:** Implement with `urllib.request` and a hand-built multipart body (`uuid` boundary).
- [ ] **Step 4:** Run the suite twice; pass.
- [ ] **Step 5:** Commit `feat(transcribe): speaches client and result filtering`.

### Task 4: Event hub and transcript files

**Files:**
- Modify: `camctl/transcribe.py`
- Test: `camctl/tests/test_transcribe.py`

**Interfaces:**
- Produces:
  - `class Hub`: `publish(event: dict) -> int` (assigns and returns a server-wide increasing SSE id; keeps the last `REPLAY_EVENTS`); `begin_session(session: str) -> None` (new "current session"; its final `line`s are kept in full for replay); `lines() -> list[dict]` (current session's `line`s and `gap`s); `subscribe(last_id: int | None) -> Subscription`.
  - `Subscription.get(timeout: float) -> tuple[int, dict] | None` (blocks; `None` on timeout); `close()`. On subscribe with `last_id=None`, the first items are the current session's `line`/`gap` events (with their original ids), then live ones. With `last_id`, every kept event with a larger id (if `last_id` is older than the buffer, behave as `None`).
  - `class TranscriptFiles(folder: str, session: str)`: `write(event: dict) -> None` (only `line` and `gap`; one JSON line, flushed; and a readable line `HH:MM:SS  Me    text` / `Them`, `--- gap: N s of audio skipped ---`); `close()`. Creates `<session>.transcript.jsonl` / `.txt` and repoints `current.transcript.*` symlinks (atomic: symlink to a temp name, `os.replace`).
  - `session_name(started: datetime, name: str) -> str` → `2026-12-02_140300_<clean>`; clean like the recorder (`[^A-Za-z0-9]+` → `_`, strip, ≤60 chars, default `call`).

- [ ] **Step 1: Write the failing tests:**
  - `test_ids_increase_across_sessions`.
  - `test_new_subscriber_gets_current_lines_then_live`: two `line`s and a `draft` in session A → subscriber sees the two lines (not the draft), then a live `draft`.
  - `test_resume_from_last_id`: subscriber with `last_id` of the 2nd event gets events 3.. including drafts.
  - `test_resume_older_than_buffer_falls_back`.
  - `test_begin_session_resets_lines`.
  - `test_slow_subscriber_does_not_block_publish`: a subscriber never reading; 10 000 publishes complete quickly and memory per subscriber is bounded (queue capped; on overflow the subscription is marked lost and `get` returns `None` forever, so the HTTP side closes the stream and the client reconnects with `Last-Event-ID`).
  - `test_files_written_and_current_links`: after two `line`s and a `gap`, the jsonl has 3 valid JSON lines, the txt has 3 lines in the readable format, `current.transcript.txt` resolves to the session file; a second session repoints it.
  - `test_session_name_sanitised`: `"../etc/pass wd"` → `..._etc_pass_wd`.
- [ ] **Step 2:** Run; fail.
- [ ] **Step 3:** Implement. `Hub` guarded by one `threading.Lock`; each subscription a `queue.Queue(maxsize=1000)`.
- [ ] **Step 4:** Run the suite twice; pass.
- [ ] **Step 5:** Commit `feat(transcribe): event hub with resume, and transcript files`.

### Task 5: One side: capture, worker, backpressure

**Files:**
- Modify: `camctl/transcribe.py`
- Test: `camctl/tests/test_transcribe.py`

**Interfaces:**
- Consumes: `PhraseDetector`, `SttClient`/`clean_text`, `Hub.publish`.
- Produces:
  - `capture_argv(sources: list[str]) -> list[str]`: one source → `ffmpeg -hide_banner -loglevel error -nostdin -f pulse -fragment_size 1280 -i <src> -ac 1 -ar 16000 -f s16le -`; several → one `-f pulse -i` each plus `-filter_complex amix=inputs=N:duration=longest:dropout_transition=0:normalize=0` before the output options.
  - `class FfmpegCapture(sources: list[str], log_path: str)`: `read(n: int) -> bytes` (b"" when ended); `alive() -> bool`; `close()` (terminate, then kill after 2 s).
  - `class Side(speaker: str, capture, stt, emit: Callable[[dict], None], next_id: Callable[[], int], language: str | None, wall_start: datetime, clock: Callable[[], float] = time.monotonic)`: `start()`, `stop()`, `alive() -> bool` (capture still delivering), `pending_finals() -> int`, `last_request_at() -> float`, property `last_voice_s`. Phrase ids come from `next_id` (one counter shared by both sides of a session); `emit` gets events without `session`, which the session adds.
- Behaviour: a reader thread reads 640-byte frames → detector → jobs. Jobs: a deque of finals plus one "latest draft" slot (a new draft replaces an unsent one). A worker thread takes the oldest final if any; a final waiting longer than `FINAL_MAX_WAIT_S` is dropped with a `gap` event (`seconds` = its audio length); otherwise, only when no final waits, the latest draft. A draft's request is skipped if it would be stale (its phrase already has a final queued). Results: `draft` for drafts (skip if `clean_text` is `None`), `line` for finals, `drop` for a final whose text is `None` after a draft with that id was emitted. Wall times: `wall_start + start_s`. On EOF the reader calls `flush()` and stops; `alive()` turns false.

- [ ] **Step 1: Write the failing tests** with `FakeCapture` (a `read` that serves from a `queue.Queue` of bytes, `b""` = end) and `FakeStt` (returns scripted results, optional per-call delay, records calls); events collected in a list:
  - `test_capture_argv_single_and_mixed` (exact lists as above).
  - `test_phrase_becomes_draft_then_line`: 2.5 s tone + 1 s silence → at least one `draft` then one `line` with the same `id`, speaker `"me"`, `start` < `end`, ISO strings.
  - `test_empty_result_drops_shown_draft`: drafts return text, the final returns `""` → `drop` with that id.
  - `test_slow_recogniser_drops_old_finals`: `FakeStt` delay 3 s, three 1.5 s phrases fed instantly → no `draft`s requested while finals wait; at least one `gap`; total wait never exceeds `FINAL_MAX_WAIT_S` + one request (real time; keep the test under 5 s by patching `transcribe.FINAL_MAX_WAIT_S` to 1.0 with `unittest.mock.patch`).
  - `test_stt_error_emits_status_and_continues`: first call raises `SttError("down")` → a `status` event with `"error"` and the message; the next phrase still becomes a `line`.
  - `test_eof_finalises_and_marks_dead`: tone then `b""` → a `line`, then `alive()` is False.
  - `test_stop_is_quiet`: `stop()` while a request is in flight → no events after `stop()` returns; both threads joined.
- [ ] **Step 2:** Run; fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the suite twice; pass. Also check with one real `FfmpegCapture(["@DEFAULT_MONITOR@"])` by hand that `read(640)` returns data within 2 s, then `close()`.
- [ ] **Step 5:** Commit `feat(transcribe): per-side capture and recogniser worker`.

### Task 6: Session

**Files:**
- Modify: `camctl/transcribe.py`
- Test: `camctl/tests/test_transcribe.py`

**Interfaces:**
- Consumes: `Side`, `Hub`, `TranscriptFiles`, `session_name`, `SttClient`.
- Produces: `class Session(name: str, language: str | None, sources: Callable[[], dict], open_capture: Callable[[list[str]], object], stt, hub: Hub, folder: str, clock=time.monotonic, now=datetime.now().astimezone)`:
  - `start() -> None` (non-blocking: the warm-up runs on a thread; status `loading` then `live`, or `error`), `stop() -> None`, `tick() -> None` (called every `SOURCES_EVERY_S` by camctl's watch loop), `state() -> dict` = `{"running", "session", "name", "language", "started", "loading", "error", "warning"}`.
  - `sources()` returns `{"mic": str, "outputs": [str]}` (camctl builds it from `callrec sources`).
- Behaviour: every event gets `session`; `line`/`gap` also go to `TranscriptFiles`. `tick()`: re-read sources; restart a side whose source list changed (status "Me now hears <src>") or whose `alive()` is False (status "restarted"); if one side's `last_voice_s` is ≥ `SILENT_SIDE_WARN_S` behind the other's, set `warning` ("No sound from your microphone for a minute: muted?" for me; "No sound from the call for a minute" for them) and emit it once until it clears; if no request for `KEEPWARM_S`, call `stt.warm()` on a thread. `stop()`: stop sides, emit `status` `stopped`, close files.

- [ ] **Step 1: Write the failing tests** (fakes from Task 5; a fake `sources` you can change; fake clock advanced by hand):
  - `test_start_loads_model_then_live`: `FakeStt.warm` blocks until released → state `loading`; released → status `live`, `loading` False.
  - `test_speaches_down_at_start` (Review Focus 1): `warm` raises `SttError` → state `error` set, readable; `tick()` retries warm; when it succeeds, `error` clears.
  - `test_lines_from_both_sides_carry_session_and_reach_files`.
  - `test_source_change_restarts_only_that_side`: change `mic` → `open_capture` called once more with the new mic; outputs untouched; a status event.
  - `test_dead_capture_restarted_on_tick` (Review Focus 4): Me capture ends mid-phrase → a `line` for the partial phrase; after `tick()`, a new capture for Me and a status.
  - `test_silent_side_warning`: Them speaks, Me silent; advance > 60 s of audio → `warning` mentions the microphone; one status event, not one per tick.
  - `test_keepwarm`: clock +241 s with no requests → `warm` called once.
  - `test_stop_while_request_in_flight` (Review Focus 2): no `draft`/`line` after `stopped`; files closed; `threading.active_count()` back to the value before `start()`.
- [ ] **Step 2:** Run; fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the suite twice; pass.
- [ ] **Step 5:** Commit `feat(transcribe): session with device following, warnings and keep-warm`.

### Task 7: camctl server integration

**Files:**
- Modify: `camctl/camctl.py`
- Test: `camctl/tests/test_transcript_http.py` (subclass `test_camctl.HttpBase`)

**Interfaces:**
- Consumes: `Session`, `Hub`, `SttClient`, `FfmpegCapture`, `parse_sources` (below).
- Produces:
  - `parse_sources(text: str) -> dict` (from `callrec sources` output; `ValueError` if no `mic` line).
  - `LANGUAGES = ("auto", "en", "ru", "uk", "de", "fr", "es", "it", "pl", "pt")`; `validate_transcript_request(body: dict) -> tuple[str, str | None]` → `(name, language)`, `"auto"` → `None`, unknown → `ValueError`.
  - `App.__init__(..., stt=None, open_capture=None)`; `App.hub = Hub()`; `App.transcript_start(name, language) -> dict`, `App.transcript_stop() -> dict`; `state()["transcript"] = session.state()` or `{"running": False}`; `watch_tick()` calls `session.tick()` when running. Sessions write to `recordings_dir`. `sources` = run `[self.callrec, "sources"]` via `self.sys.run` + `parse_sources`.
  - Routes: `POST /api/transcript` `{"action": "start"|"stop", "name", "language"}` → `{"ok": True, "state": …}`; `GET /api/transcript` → `{"session": state, "lines": hub.lines()}`; `GET /api/transcript/stream` → `text/event-stream`, headers `Cache-Control: no-store`, `Connection: close`, `X-Accel-Buffering: no`; set `close_connection = True`; write `id: N\ndata: <json>\n\n` per event, `: keepalive\n\n` every `SSE_KEEPALIVE_S`; honour `Last-Event-ID`; return when the subscription is lost or a write fails (`BrokenPipeError`, `ConnectionResetError`), always closing the subscription.
  - `main()`: `stt=SttClient(os.environ.get("CAMCTL_STT_URL", ...), os.environ.get("CAMCTL_STT_MODEL", ...))`, `open_capture=lambda srcs: FfmpegCapture(srcs, os.path.join(state_dir, "capture.log"))`.
  - `/api/state` must stay fast: `Session.state()` takes no lock held across a network request.

- [ ] **Step 1: Write the failing tests** (`FakeSystem` answers `callrec sources` with fixed text; fake `open_capture`/`stt` from `test_transcribe`):
  - `test_parse_sources`, `test_validate_transcript_request` (`"xx"` → `ValueError`; name sanitising is in `session_name`).
  - `test_start_stream_stop` (keep-alive client and a raw socket SSE reader): start → `/api/state` shows running; feed both fake captures; the stream yields `draft`, `line` for me and them, each with `id:` lines; stop → `status` `stopped`; files exist in the recordings folder.
  - `test_reconnect_with_last_event_id`.
  - `test_two_clients_one_disconnects` (Review Focus 3): close client A's socket; client B still gets the next `line`; the server's thread count returns to its earlier value within 2 s.
  - `test_bad_requests` (Review Focus 5): unknown language → 400; `{"action": "x"}` → 400; `name="../etc/pass wd"` → files named with `etc_pass_wd`, inside the recordings folder.
  - `test_foreign_origin_rejected`: `GET /api/transcript/stream` with `Origin: http://evil.example` → 403.
  - `test_recordings_list_ignores_transcripts`: the existing recordings list still shows only `.mp3`.
  - The whole existing suite still passes (webcam unaffected).
- [ ] **Step 2:** Run; fail.
- [ ] **Step 3:** Implement.
- [ ] **Step 4:** Run the suite twice; pass.
- [ ] **Step 5:** Commit `feat(camctl): live transcription API and SSE feed`.

### Task 8: Page panel

**Files:**
- Modify: `camctl/index.html`

**Interfaces:**
- Consumes: the Task 7 routes and `state().transcript`.

Card "Live text" after "Call recorder", in the existing card style: a row with Start/Stop button (`id="txBtn"`), language `<select id="txLang">` (Auto, English, Russian, Ukrainian, German, French, Spanish, Italian, Polish, Portuguese → `LANGUAGES`), name input shared with the recorder's style (`id="txName"`); a status line (`id="txStatus"`: live / loading model… / error text / warning, in the existing `.note`/`.note.err` styles); a scrolling list (`id="txList"`, monospace time, bold speaker "Me"/"Them", text; drafts grey/italic and replaced in place by `id`; `drop` removes; `gap` as a muted line). `EventSource("/api/transcript/stream")` opened once on load; it reconnects by itself with `Last-Event-ID`. Auto-scroll only when already at the bottom. Lines from a new `session` clear the list.

- [ ] **Step 1:** Implement.
- [ ] **Step 2: Check in the real browser** (camctl running from this repo, fake-free): open the page, Start with speaches up, play a recorded call through the speakers' monitor while speaking into the mic; see drafts turn into Me/Them lines, the language select change take effect on restart, Stop. Screenshot for the user.
- [ ] **Step 3:** Run the suite twice (nothing should change); commit `feat(camctl): live text panel`.

### Task 9: speaches port, docs, end-to-end, push

**Files:**
- Modify: `README.md`; `~/Dev/hardware_assist/scripts/openwebui_up.sh` (add `-p 127.0.0.1:8000:8000` to the speaches `docker run`; that repo stays uncommitted, per the user); `~/Dev/hardware_assist/docs/system-info.md` (one line: speaches host port, why).

- [ ] **Step 1: Publish the speaches port.** Read `openwebui_up.sh`'s `ensure` to see whether it recreates an existing container. Then `docker stop speaches && docker rm speaches` and recreate it with the script (or the exact `docker run` it holds plus the port). Expected: `curl -s 127.0.0.1:8000/v1/models` lists the model; Open WebUI voice input still works (`docker exec open-webui curl -s http://speaches:8000/health`). Tell the user before doing this (Open WebUI voice input is down for about a minute).
- [ ] **Step 2: README.** Add "Live text" to Use and How it works; a "For other programs and AI agents" section with the event format, the three ways in, and these commands: `tail -n +1 -f ~/Recordings/calls/current.transcript.txt`, `curl -sN http://127.0.0.1:8787/api/transcript/stream`; the speaches requirement and `CAMCTL_STT_URL`/`CAMCTL_STT_MODEL`; the headset limit (open speakers put the other side's voice under "Me"); extend the consent note to live transcription; the security note (any local program, and apps on an old phone while it streams, can read the feed).
- [ ] **Step 3: End to end.** Restart camctl from this repo (`camctl stop; camctl`). Start Live text; play ~1 min of a recorded call while speaking; then `tail` the current files and `curl -N` the stream from a shell, as an agent would. Expected: lines within ~1 s of each pause, Me/Them correct, no text during silence. Report measured delay and anything wrong to the user honestly.
- [ ] **Step 4:** Run the suite twice; `bash -n scripts/*.sh`; commit README; push; watch CI (`gh run watch --exit-status`) until green on 3.10/3.12/3.13.
- [ ] **Step 5:** Update memory (`project_phonecam_callrec.md`) and `hardware_assist/docs/system-info.md` (uncommitted there).
