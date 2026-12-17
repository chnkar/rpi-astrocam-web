[README.md](https://github.com/user-attachments/files/36264033/README.md)
# ASTRA CAM — Raspberry Pi 3B + Camera Module V2

A dark red astrophotography web interface with live MJPEG preview, separate full-resolution still capture, DNG/JPEG output, organised burst capture, H.264 MP4 video, a selected-folder write-speed test, safe capture-folder clearing, and ZIP export.

## Features

- **Live preview:** Picamera2/libcamera with an MJPEG stream for smoother Wi-Fi viewing. Stream resolution, ISO-equivalent gain, and shutter can be adjusted independently of stills.
- **Still photos:** full-resolution DNG (RAW sensor data) or JPEG capture; select resolution, ISO-equivalent gain and exposure time. The selected settings remain in the controls after capture.
- **Burst:** 10, 20, 30, ... 100 images. Each burst is saved into a numbered `BURST1`, `BURST2`, `BURST3`, ... subfolder directly inside the configured capture folder. Existing numbered burst folders are detected so a name is not reused. Normal single photos are saved directly in the capture root. The camera stays in still-capture mode for the whole burst: the app waits for each request to complete, saves it, releases the request, and only then requests the next fresh frame. The live preview returns only after the full burst completes or an error stops it.
- **Video:** compressed H.264 inside standard `.mp4` files at 1920×1080 or 1280×720 and a requested 20 or 30 fps. Target bitrates are 10 Mb/s for 1080p and 5 Mb/s for 720p. The preview pauses while recording and restarts when recording stops.
- **Storage test:** writes and `fsync`s a temporary 32 MiB file in the selected capture folder, measures sequential write speed, and removes the test file. This checks that the path is writable and gives a practical write-throughput estimate.
- **Clear folder:** deletes files and subfolders inside the selected capture folder after a browser confirmation; it leaves the folder itself in place. Symlinked children are unlinked rather than followed. Do not point the capture path at a folder containing files you want to keep.
- **Download All:** creates a ZIP of all supported images, MP4s, and video sidecars recursively. Burst subfolder paths are retained inside the ZIP.

## Camera notes

- **Library:** Picamera2/libcamera. On Raspberry Pi OS, install Picamera2 from `apt` so its Python modules match the system camera libraries.
- **ISO:** Picamera2 exposes analogue gain, not a universally calibrated ISO setting. The UI maps ISO 100/200/400/800/1600 approximately to analogue gain 1/2/4/8/16. Actual sensitivity varies by sensor mode and gain limits.
- **Exposure:** the shutter dropdown specifies exposure time in microseconds, including 1/16 s (62,500 µs). Exposures longer than the frame period reduce the preview frame rate; long still exposures and 100-photo bursts take time.
- **Sensor resource:** the camera has one sensor. Capturing stills with different settings requires switching camera configuration, so the live preview pauses and then restores its streaming settings.
- **Video codec:** H.264 MP4 is compressed, so the file is not RAW/lossless. Picamera2's `PyavOutput` is preferred; the app can fall back to `FfmpegOutput` if available. A still photo's DNG remains RAW.
- **FPS:** 20 or 30 fps is requested via `FrameDurationLimits` where the camera stack exposes it. Actual frame rate/timing can depend on the sensor mode, encoder, and filesystem; verify a test MP4 if exact timing matters.

## Burst SD-write synchronisation

In the Still Capture panel, enable **Wait for each burst photo to finish writing to SD before the next photo** when you prefer durability over burst speed. The app closes the Picamera2 request, calls `fsync` on each completed image, then calls `fsync` on the containing directory before asking Picamera2 for the next frame. For a burst, the new burst directory entry is also synchronised. The still configuration always uses `queue=False`, and each capture requests a fresh frame with `capture_request(flush=True)` (with a compatibility fallback for older Picamera2). This avoids reusing an already queued frame even when the SD-sync checkbox is off. The checkbox additionally calls `fsync` on each saved file and its containing directory before continuing. It also synchronises a single image if you click Capture Still while it is checked.

This adds the camera frame interval, image encoding/write time, and SD-card flush latency to each image's turnaround time. A 1/16-second exposure (62.5 ms) is not inherently a problem: the burst will simply slow down if saving and flushing takes longer than the exposure. `fsync` is the normal Linux request to flush file data and directory metadata, but no software can guarantee against an SD card/controller that incorrectly reports successful flushes or against physical device failure.

## SD / USB write-speed check

Use **TEST SD WRITE SPEED** in the storage panel. It writes 32 MiB to the selected output folder, flushes and synchronises it to storage, times the operation, then deletes the temporary file. The app recommends approximately:

- **1080p MP4:** at least 2.5 MiB/s sustained write speed (about 2× headroom over the configured 10 Mb/s encoded stream).
- **720p MP4:** at least 1.25 MiB/s sustained write speed (about 2× headroom over the configured 5 Mb/s stream).

These are simple safety targets, not guarantees. A short sequential test cannot prove long-duration sustained performance, and card speed may change as the card fills or heats up. For critical video, test a longer recording and inspect the result.

## Install on Raspberry Pi OS 13 (Trixie)

```bash
sudo apt update
sudo apt full-upgrade -y
sudo apt install -y python3-picamera2 python3-flask python3-av ffmpeg
```

`python3-av` supplies the preferred PyAV MP4 output path. `ffmpeg` is included for the fallback output route if needed.

Check that the camera is visible:

```bash
rpicam-hello --list-cameras
```

If the camera is missing, verify the CSI ribbon cable orientation and seating. Do not install Picamera2 from `pip` over the OS package installation.

## Run

Copy `astrocam_rpi3.py` to the Pi and run:

```bash
python3 astrocam_rpi3.py
```

Find the Pi's Wi-Fi/LAN IP address:

```bash
hostname -I
```

On another device connected to the same trusted Wi-Fi/LAN, open:

```text
http://<PI-IP-ADDRESS>:5000
```

The default capture folder is `~/AstroCaptures`. You can set a different path in the Storage & Export panel, including a mounted USB drive if it is mounted and writable.

## Use

1. Apply live stream settings independently of capture settings.
2. Set still resolution, gain, shutter, and DNG/JPEG format. Use **CAPTURE STILL** for one image or choose a burst count and click **BURST**.
3. In Video Mode, select 1080p or 720p and 20 or 30 fps, then start/stop MP4 recording. The preview returns when recording stops.
   - Tick **Record straight to this device** to send the video to the browser instead of saving it on the Pi. See *Recording straight to the viewing device* below.
4. Run **TEST SD WRITE SPEED** against the actual folder selected for saving.
5. Use **DOWNLOAD ALL · ZIP** to download the folder recursively or **DELETE CAPTURE CONTENTS** to empty it. Delete requires browser confirmation and cannot be undone.
6. Use **SHUT DOWN RASPBERRY PI** at the bottom of the page to run `sudo shutdown now`. A browser confirmation is required.

## Recording straight to the viewing device

With **Record straight to this device** ticked, the Pi writes nothing to its SD card. The hardware H.264 encoder feeds `ffmpeg`, which only repackages the stream (`-c copy`, very little CPU) into a fragmented MP4, and the browser receives it as one download that grows while recording. Press **STOP & FINISH DOWNLOAD** to close the file.

- Requires `ffmpeg` (already in the install command).
- Uses lower bitrates than normal recording (1080p 6 Mb/s, 720p 3 Mb/s) so 2.4 GHz Wi-Fi, such as a Pi Zero 2 W's, can keep up.
- Keep the page and the download open. Closing the tab or cancelling the download stops the recording.
- If the Wi-Fi drops, the part already downloaded stays playable, because the MP4 is fragmented.
- If the network is slower than the bitrate, the encoder drops frames instead of filling the Pi's memory.
- Works in Chrome, Edge and Firefox on desktop and Android. Test Safari on iPhone/iPad before relying on it.

## Troubleshooting

- **Camera error:** run `rpicam-hello --list-cameras`, inspect cable seating, and make sure no other application owns the camera.
- **Video output not available:** ensure `python3-av` and `ffmpeg` are installed, then run the app from the OS Python environment.
- **Slow preview:** reduce the stream to 640×480 or 320×240 and keep live shutter times short.
- **Slow SD test:** use a reputable high-endurance/high-speed SD card or a mounted USB SSD; check free space and filesystem permissions.
- **Folder permission error:** select a folder writable by the user running ASTRA CAM. Do not run the app as root solely to work around permissions.
Sometimes, a drive might not get automatically mounted in headless mode. mount the drive in ui in this case then launch script

For auto launching scripts at startup, create a SYSTEM MD SERVICE:- details not given here. Output can be accessed through SSH.
## Enable the shutdown button

The shutdown action runs `sudo -n shutdown now`, so it will fail safely instead of waiting for a password that cannot be typed into the web interface. Grant only the specific shutdown command to the Linux account that runs ASTRA CAM:

1. Check the command path and account name:

   ```bash
   command -v shutdown
   whoami
   ```

2. Open a sudoers drop-in with validation:

   ```bash
   sudo visudo -f /etc/sudoers.d/astrocam-shutdown
   ```

3. Add one line, replacing `YOUR_USERNAME` and `/usr/sbin/shutdown` with the actual values from the commands above:

   ```text
   YOUR_USERNAME ALL=(root) NOPASSWD: /usr/sbin/shutdown now
   ```

4. Test the exact permission before relying on the button:

   ```bash
   sudo -n -l "$(command -v shutdown)" now
   ```

   This lists permission for the exact command without running it. If the web button reports a permission error, verify the executable path and argument rule with `sudo -l` and `visudo`.

The shutdown button is destructive by design. Keep the app on a trusted local network.

## Network safety

The web interface has no authentication. Use it only on a trusted local network and never expose port 5000 directly to the public internet; anyone who can access it can change settings, record, download, delete captures, or request shutdown.
