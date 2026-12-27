# Argus Clips

Argus Clips watches live Twitch channels, finds the moments where chat suddenly spikes, has an AI model review each one, adds captions, renders a vertical clip and sends it to Telegram. Approved clips can be posted to YouTube, Instagram and TikTok through the Zernio posting service.

> **Status: no longer actively developed.** This is a snapshot shared as a showcase of what the code can do. It is not maintained, and it may not work unchanged with current versions of the APIs it calls.

## What it does

Argus is a single Python program. It runs several loops at once:

- records each listed Twitch channel into a rolling buffer on disk
- reads that channel's chat and looks for spikes in activity
- cuts the footage around each spike and reviews it with an AI model
- makes a finished 1080x1920 clip with burned-in captions and sends it to Telegram
- posts clips that pass its rules, and keeps a record of every post

A small web dashboard shows the clips, their status and their posts. Telegram carries the same feed, with buttons to approve, reject or post a clip.

## Pipeline

1. **Record.** `streamlink` reads the public stream and `ffmpeg` writes it into 4-second MPEG-TS segments in a rolling buffer, with gap detection and restarts when a download stalls.
2. **Read chat.** One read-only IRC connection to Twitch serves every channel. Messages are scored by a small lexicon (hype reactions count more, commands count nothing) and written to disk with usernames replaced by salted hashes.
3. **Detect.** A pure-logic detector compares each window of chat against a recent baseline. A moment starts when the rate rises well above normal with enough different chatters, and ends when it settles. Cooldowns and per-hour limits stop one busy stream flooding the queue.
4. **Cut.** The footage is cut around the moment, with pre- and post-roll, within length limits.
5. **Transcribe.** Speech-to-text with word timings uses a hosted Whisper model through Groq, with OpenAI as an optional paid fallback.
6. **Find the facecam.** OpenCV's YuNet face detector looks for the streamer's webcam box in a dozen stills, so the layout can be chosen.
7. **Review.** A cheap model screens out moments that are clearly not worth a look (raids, polls, sub trains). A larger model then looks at stills, transcript and chat, scores the clip, picks its start and end, writes a title and caption, and raises risk flags. A daily spending cap applies.
8. **Caption and render.** Word-by-word captions, a hook title and a handle line are written as one ASS subtitle file, and `ffmpeg` burns them in. Three layouts are supported: `stack` (facecam above gameplay), `blur` (used when no facecam is found) and `wide` (the whole frame over a blurred fill).
9. **Gate.** Each clip either posts by itself or waits for a tap, depending on its score, the review's confidence and the channel's settings. Daily caps, a minimum gap between posts, warm-up limits for new accounts and a rest rule for poorly performing accounts all apply.
10. **Post.** Accepted clips go to the posting service, which uploads them to the connected accounts. Argus records each post and its outcome.
11. **Clean up.** Raw footage and clips are deleted after configurable numbers of days.

## Features

- Per-channel recording and chat reading, with automatic reconnects and a limit on streams recorded at once
- Spike detection that can be replayed over logged chat for tuning
- AI review with a screening stage, a daily cost cap and a fallback to unreviewed clips
- Captions, layouts and a stills-and-facecam detector rendered with ffmpeg
- Telegram feed with approve, reject and post buttons
- Web dashboard, optionally available on the home network behind a password
- Posting rules: daily caps, gaps between posts, warm-up and rest limits
- Usage warnings for the AI credit and the transcription allowance
- Reports on post performance, and re-making a clip from its saved footage (triggered from the dashboard)
- Campaign rules in config (banner, length limits, required tags, allowed platforms, facecam) for clips made for a paid campaign

## Requirements

- Windows (the recorder helpers and the start and stop scripts are written for Windows)
- Python 3.12 (the version the dependencies were tested with)
- `ffmpeg` and `ffprobe` on the PATH, or their paths set in `config.toml`
- `streamlink` on the PATH, or its path set in `config.toml`
- API accounts you are entitled to use: Anthropic (review), Groq (transcription), Zernio (posting) and Telegram (feed), plus OpenAI if you want the fallback
- Enough disk space for the rolling buffer and the kept footage. The `[keep]` settings control how much is retained.

## Setup

```powershell
py -3.12 -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
copy .env.example .env
```

Then open `.env` and fill in the keys you have. Leave any key blank if you do not use that service. Run `check` to see what is missing.

## Configuration

Settings live in `config.toml`. The file in this repository is an example: it uses made-up channel names (`example_streamer`) and has automatic posting switched off. Edit it for your own channels. Unknown keys are rejected at start-up, so a typo fails loudly.

- `[paths]` sets `data_root`, where footage, clips, logs and the database are kept.
- `[tools]` sets the paths to `ffmpeg`, `ffprobe` and `streamlink` if they are not on the PATH.
- `[recorder]`, `[detector]` and `[cut]` control recording, spike detection and clip lengths.
- `[review]` sets the models, the daily spending cap, the score bars and the auto-post thresholds.
- `[keep]` sets how long raw footage and clips are kept.
- `[posting]` sets the daily caps, gaps and warm-up rules.
- `[dashboard]` sets the port, and whether other devices on the network may open the page.
- `[usage]` sets the credit and allowance figures that drive the warnings.
- `[[channels]]` lists each channel to record. `auto_post` and `never_post` decide whether its clips may post without a tap.
- `[[campaigns]]` describes a paid campaign's rules, and `[[pages]]` describes a separate set of accounts with its own limits.

Secrets such as API keys, the Telegram token and the dashboard password belong in `.env`, not in `config.toml`.

## Commands

Run every command from the project folder with `.venv\Scripts\python.exe -m argus <command>`.

| Command | What it does |
|---|---|
| `run` | Start watching every channel in `config.toml`. `--chat-only` reads chat without recording video. |
| `status` | Show what a running instance is doing. |
| `stop` | Stop a running instance cleanly. |
| `check` | Confirm settings, tools and keys are present, and that the program loads. |
| `cut --channel NAME --last 60` | Save the last seconds of a channel's buffer as raw footage. |
| `inject --channel NAME` | Make a clip from the last 40 seconds as if chat had spiked. Needs a running instance. |
| `replay --channel NAME` | Run logged chat back through the detector, for tuning. |
| `cleanup` | Show what old footage would be deleted. Deletes nothing. |
| `clearout` | List clips that were never posted and scored under a bar. Deletes only with `--delete`. |
| `report` | Show post performance by clip, channel, score, length and layout. |
| `accounts` | List the accounts the posting service can post to. Posts nothing. |
| `post-test --platform NAME` | Upload a private ten-second test card to one platform. |

The `tools` folder holds helper scripts for checking live channels, measuring latency and generating the banner and logo.

## Running the tests

```powershell
.venv\Scripts\python.exe -m pytest
```

The tests use temporary folders for their data. Some tests call `ffmpeg`, so it must be installed for a full run.

## Known limits

- It is built for Windows. Some helpers rely on Windows process handling.
- Twitch is the only source. Other platforms are not implemented.
- Posting depends on the posting service and on each platform's current rules. Platforms can reject or suppress posts, and Argus cannot see a platform's internal reasons.
- AI review costs money and can be wrong. Its scores and flags are advice, not a guarantee that a clip is safe or fair to post.
- Argus cannot see the real balance of the AI account. The credit figure in `[usage]` has to be kept up to date by hand.
- Speech-to-text and face detection are approximate. Captions can be wrong, and the facecam detector can miss the webcam.
- The automated tests cover the logic and the interfaces. They do not replace a live run against the real services.

## Clipping rights

Argus records live streams and posts clips of them. You need the right to do this: the streamer's permission, a licence, or a campaign brief that allows it. Check the terms of each platform and campaign before you post. The authors do not provide any such permission.

## Licences

The code is released under the MIT licence (see `LICENSE`).

The face detection model in `assets/models/` is YuNet, from the OpenCV Zoo. Its README says it is MIT licensed, and the model originates from ShiqiYu's libfacedetection.train repository. The caption font in `assets/fonts/` is Montserrat ExtraBold, licensed under the SIL Open Font License (see `assets/fonts/OFL.txt`).
