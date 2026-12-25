<p align="center">
  <img src="docs/hero.png" alt="Alert! Alert! — create consistent stream alerts from any source, in four steps: clip, crop, trim, export" width="100%">
</p>

**Create consistent stream alerts from any source. From idea to done, fast.**

Alert! Alert! is a small native desktop app for streamers: pull in a clip from a URL or a local file, crop and trim it, and export a clean alert — without opening a full editor.

![Python](https://img.shields.io/badge/Python-3.10+-blue?logo=python&logoColor=white)
![PySide6](https://img.shields.io/badge/PySide6-Native-41cd52?logo=qt&logoColor=white)
![FFmpeg](https://img.shields.io/badge/FFmpeg-Powered-orange?logo=ffmpeg&logoColor=white)
![License](https://img.shields.io/badge/License-Apache_2.0-blue)

---

## Supported platforms

<p align="center">
  <img src="docs/platforms.png" alt="Sources: local files, YouTube, Instagram, TikTok, Facebook — more coming soon" width="100%">
</p>

---

## What it does

<p align="center">
  <img src="docs/editor.png" alt="The editor: the clip list, the preview with its crop box, the trim timeline and the export settings" width="100%">
</p>

1. **Clip** — paste a video URL (via yt-dlp), pick a local file, or drop files on the window.
2. **Crop** — choose a shape (1:1, 16:9, 9:16, 4:3, 3:4, 21:9), then drag or resize the box. The export is square; other shapes get black bars.
3. **Trim** — drag the handles on the waveform, or use the keyboard.
4. **Export** — pick size and quality, even out the volume, add fades, and freeze the last frame for up to 5 seconds. You can cancel at any time.

Two extras when you need them:

- **Swap sound or picture** — use a separate audio track, or an image in place of the video.
- **Batch** — line up several clips, each with its own crop, trim and swaps, and **Export all** in one go.

<p align="center">
  <img src="docs/add-clip.png" alt="The start screen: paste a link or add a file" width="70%">
</p>

It's a native PySide6 (Qt Widgets) app — no web server and no embedded browser. Windows releases use a portable folder so the app does not need a self-extracting executable.

---

## Quick start

### Download the app

1. Grab `alert-alert-windows-x64.zip` from the [latest release](https://github.com/thedeutschmark/alert-alert/releases/latest).
2. Extract the whole archive, then run `alert-alert\alert-alert.exe`. Keep the `_internal` folder beside the executable; Python is not required.
3. On first launch, if **FFmpeg** or **yt-dlp** aren't found, the app offers a one-click setup. Nothing downloads until you click, and every downloaded tool must match its publisher-provided SHA-256 checksum before Alert! Alert! installs or runs it.

The release also includes `alert-alert-windows-x64.zip.sha256` so you can verify the archive itself.

### Run from source

```bash
git clone https://github.com/thedeutschmark/alert-alert.git
cd alert-alert
pip install -r requirements.txt
python native_app.py
```

Requirements: Windows (primary target), Python 3.10+, and internet access for URL loading and runtime setup.

---

## Keyboard shortcuts

| Key | Action |
| --- | --- |
| `Space` | Play / pause |
| `I` / `O` | Set trim in / out at the playhead |
| `←` / `→` | Seek ∓1s |
| `,` / `.` | Nudge ∓0.1s |
| `J` / `L` | Seek ∓5s |
| `Home` / `End` | Jump to start / end |
| `Shift`+arrows | Move the crop box |
| `↑` / `↓` | Volume up / down |
| `+` / `−` | Make the crop box larger / smaller |
| `R` | Reset crop to Original |
| `PgUp` / `PgDn` | Previous / next clip in queue |
| `Ctrl`+`E` | Export all |
| `Tab` | Move through every control; arrow keys choose inside a row of options |

---

## Menu

- **Open output folder**, **Set save folder…** — where your alerts go.
- **Check dependencies** — see FFmpeg / ffprobe / yt-dlp status anytime, and install what is missing.
- **Update yt-dlp** — pull the latest yt-dlp and verify its publisher checksum before replacing the installed copy.
- **Show log terminal** — open a console alongside the app for live logs (off by default; also `--console` on launch).
- **Take the tour** — replay the guided walkthrough (loads a sample clip if your queue is empty).

---

## Building the Windows release

```bash
pip install -r requirements-build.txt
python -m PyInstaller --clean --noconfirm AlertNative.spec
```

Produces `dist/alert-alert/alert-alert.exe`. Run `build.bat` to also create `dist/alert-alert-windows-x64.zip`. `AlertNative.spec` excludes QtWebEngine, disables UPX, embeds Windows product/version metadata, and builds a normal portable folder instead of a self-extracting one-file executable.

Pushing a `v*` tag builds the portable archive with pinned tooling, scans the complete folder with Microsoft Defender, and publishes the ZIP plus its SHA-256 file. The workflow does not publish a standalone executable.

---

## Troubleshooting

- **Downloads/exports fail on a fresh machine** → FFmpeg or yt-dlp isn't installed. Use the first-run setup prompt, or install them yourself.
- **A link won't download, or the site asks for a sign-in** → run **Update yt-dlp** from the App menu first; sites change often and old versions stop working. For YouTube, install optional `deno` if it still fails.
- **Authenticated or age-restricted URL** → Alert! Alert! does not read browser cookies. Download content you are authorized to use separately, then add the local file.

---

## deutschmark's other apps

<table>
<tr><td align="center" width="56"><img src=".github/apps/pathos.svg" width="44" alt=""></td><td><a href="https://yourpathos.app"><b>Pathos</b></a><br>Worker-side job search with source-linked roles, evidence-checked resumes, and application tracking.</td></tr>
<tr><td align="center" width="56"><img src=".github/apps/markskill.svg" width="44" alt=""></td><td><a href="https://github.com/thedevmark/markskill"><b>Markskill</b></a><br>A product-engineering skill for AI agents: trace behavior to its owner, fix root causes, shape interfaces around real tasks, and verify claims with evidence.</td></tr>
<tr><td align="center" width="56"><img src=".github/apps/auto-iphone-uploader.svg" width="39" alt=""></td><td><a href="https://github.com/thedevmark/auto-iphone-uploader"><b>Auto iPhone Uploader</b></a><br>Write a video's title and captions once on your PC, then post it from the real apps on your iPhone. Early preview.</td></tr>
<tr><td align="center" width="56"><img src=".github/apps/streamer-online.png" width="44" alt=""></td><td><a href="https://streamer.deutschmark.online"><b>Streamer Online</b></a><br>Build OBS scenes and browser-source overlays with connected streamer tools.</td></tr>
<tr><td align="center" width="56"><img src=".github/apps/forgetmenot.png" width="32" alt=""></td><td><a href="https://github.com/thedevmark/forgetmenot"><b>ForgetMeNot</b></a><br>A local-first Twitch bot that remembers regulars, callbacks, and stream lore.</td></tr>
</table>

<sub>All projects → <a href="https://github.com/thedevmark">github.com/thedevmark</a></sub>

---

## Acceptable use & disclaimer

Alert! Alert! is a general-purpose video utility. It does not download, host, or distribute any copyrighted content. URL loading is delegated to **yt-dlp** — an independent open-source project — and media decoding/encoding to **FFmpeg**. Alert! Alert! does not contain any video-downloading code itself; see [THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt).

**You are solely responsible** for ensuring you have the legal right to download, modify, or redistribute any content you process with this tool. Use it on video you own, video you have permission to use, or content available under licenses that permit reuse (Creative Commons, public domain, fair use under your local law). Respect the terms of service of any platform you interact with and the copyright of the original creators.

The authors of Alert! Alert! accept no liability for misuse. The software is provided "as is" without warranty of any kind, as set out in the LICENSE file. The first launch of the app requires you to acknowledge this disclaimer before use.

## License

Apache License 2.0 — see [LICENSE](LICENSE). Third-party runtime notices are in [THIRD_PARTY_NOTICES.txt](THIRD_PARTY_NOTICES.txt).

## Credits

Created by **deutschmark**. Built with [FFmpeg](https://ffmpeg.org/), [yt-dlp](https://github.com/yt-dlp/yt-dlp), and [PySide6](https://doc.qt.io/qtforpython-6/).
