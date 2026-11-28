# phonecam

Use an Android phone as a webcam on Linux, over the USB cable, controlled from a small local web page. A call recorder is included, since the same page was the natural place for it.

The phone's camera shows up as a normal camera named **Phone Camera** (a v4l2loopback device), so Chrome, Teams, Meet, OBS and anything else can use it.

There are two ways to get the picture across, and the control page picks one by itself:

| Phone | How | Needs on the phone |
|---|---|---|
| Android 12 or newer | [scrcpy](https://github.com/Genymobile/scrcpy) reads the camera directly | USB debugging |
| Older (tested: Galaxy S9, Android 10) | A web page in the phone's Chrome sends the camera picture back over USB | USB debugging, Chrome |

Nothing is installed on the phone in either case.

## Requirements

- Linux with the `v4l2loopback` kernel module
- `adb`, `ffmpeg`, Python 3.10+ (standard library only)
- `scrcpy` 3.x for Android 12+ phones
- For the recorder: PipeWire (`wpctl`, `pactl`)

## Setup

1. Load the virtual camera at boot:

   ```sh
   echo v4l2loopback | sudo tee /etc/modules-load.d/v4l2loopback.conf
   echo 'options v4l2loopback video_nr=10 card_label="Phone Camera" exclusive_caps=1' \
     | sudo tee /etc/modprobe.d/v4l2loopback.conf
   sudo modprobe v4l2loopback
   ```

2. On the phone, turn on USB debugging: Settings → About phone → tap *Build number* 7 times, then Developer options → USB debugging. Plug it in and accept the "Allow USB debugging?" prompt.

3. Optional: link the scripts onto your PATH:

   ```sh
   ln -s "$PWD/scripts/camctl.sh" ~/.local/bin/camctl
   ln -s "$PWD/scripts/phonecam.sh" ~/.local/bin/phonecam
   ln -s "$PWD/scripts/callrec.sh" ~/.local/bin/callrec
   ```

4. Optional, for the phone's microphone (Android 12+ phones): install the "Phone Mic" virtual microphone, a PipeWire loopback:

   ```sh
   systemctl --user enable --now "$PWD/scripts/phone-mic.service"
   ```

## Use

```sh
camctl          # opens http://127.0.0.1:8787: lens, zoom, start/stop, recorder, recordings
```

Then pick **Phone Camera** in your call app.

For an older phone, *Start camera* opens the camera page in the phone's Chrome. Allow camera access the first time, lay the phone sideways, and keep that page on screen.

The pieces also work on their own:

```sh
phonecam [front|back] [zoom 1-4] [mic]   # Android 12+: stream until Ctrl+C
callrec                                  # start or stop a recording (see callrec.sh for options)
```

## How it works

- **Android 12+:** `scripts/phonecam.sh` runs `scrcpy --video-source=camera --v4l2-sink=/dev/video10`. Zoom is a centre crop of the 1920x1080 capture.
- **Older phones:** `camctl` runs `adb reverse tcp:8787 tcp:8787` and opens `http://localhost:8787/phone` in the phone's Chrome. `localhost` counts as a secure page, so the camera API works over plain HTTP. The page crops to 16:9 and applies zoom. It encodes 1280x720 JPEG frames in three web workers and posts them to `/api/frame`. There, `ffmpeg -f mjpeg … -f v4l2` writes them into the virtual camera. Measured on a Galaxy S9: about 24 fps, which is the rate its camera delivers to the browser. Lens and zoom changes go back to the phone in each frame's reply.
- **Phone Mic:** with `mic` (or Mic → Phone on the control page), scrcpy also sends the phone's microphone into `phone-mic.service`, which shows up as the input **Phone Mic**. The browser path for older phones has no microphone. The audio routing is tested; a full run with a real phone mic is not yet.
- If the phone drops (unplugged, camera taken by another app), camctl restarts the stream or restores the USB tunnel by itself until you press Stop.
- `scripts/callrec.sh` mixes one microphone (Phone Mic while it is live, else a Bluetooth headset, else the default) with the monitor of every output device into an MP3 in `~/Recordings/calls`.

## Security notes

- The control page listens on `127.0.0.1` only. It rejects requests whose `Host` or `Origin` is not its own, which blocks other websites and DNS rebinding.
- While an older phone is streaming, `adb reverse` makes the same port reachable from the phone. Any app on that phone could then use the control API. That is fine for your own phone; keep it in mind for one you don't trust.

## Recording calls

Laws on recording calls differ by country and state; many require the consent of everyone on the call. Tell the other participants and follow your local law.

## Tests

```sh
cd camctl && python3 -m unittest discover -s tests
```

The tests run the real HTTP server on a real socket. Only adb, scrcpy, ffmpeg and the process table are faked.

## License

MIT
