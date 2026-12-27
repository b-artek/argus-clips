"""From a raw clip to a finished one: stills, facecam, transcript, review, captions, render.

One call to Pipeline.process() does the lot for one clip and never raises: every
failure ends as an outcome with a state and a reason, so one bad clip cannot
take the program down. It is plain blocking code, run in a worker thread.

States a clip can end in:
  rendered      finished video on disk
  screened_out  the cheap first check said the chat burst was not a moment
  rejected      the full review said it was not worth posting
  failed        something broke; the reason is recorded
"""

from __future__ import annotations

import json
import logging
import shutil
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import cv2

from ..config import CampaignCfg, ChannelCfg, Config
from .captions import credit_y, write_ass
from .facecam import Facecam, find_facecam
from .media import MediaError, extract_audio, extract_keyframes, probe, spread
from .render import render
from .review import Review, ReviewError, Reviewer, Still, hides_game, unreviewed
from .stt import Transcriber, Transcript

log = logging.getLogger(__name__)

STILL_WIDTH = 768  # stills sent to the reviewer
FACECAM_STILLS = 12
BANNER_DROP = 24  # a banner graphic is taller than the line of text it replaces, so it sits this much lower


@dataclass(frozen=True, slots=True)
class ClipJob:
    clip_id: int
    moment_id: int
    channel: ChannelCfg
    folder: Path  # holds raw.ts and moment.json; everything else is written here too
    raw: Path
    raw_start: float  # wall-clock time of the first frame of raw.ts
    onset_ts: float
    peak_ts: float
    close_ts: float
    z_peak: float
    unique_chatters: int
    chat_sample: tuple[str, ...]
    campaign: CampaignCfg | None = None  # the rules of the paid campaign this channel is tied to, if any


@dataclass(slots=True)
class ClipOutcome:
    state: str
    out: Path | None = None
    layout: str | None = None
    review: Review | None = None
    reviewed: bool = False  # False when the clip was made without an AI review
    transcript_text: str = ""
    reason: str = ""
    timings: dict = field(default_factory=dict)
    cost_usd: float = 0.0


class Pipeline:
    def __init__(self, cfg: Config, *, encoder: str, transcriber: Transcriber | None = None,
                 reviewer: Reviewer | None = None):
        self.cfg = cfg
        self.encoder = encoder
        self.transcriber = transcriber
        self.reviewer = reviewer

    def process(self, job: ClipJob) -> ClipOutcome:
        timings: dict[str, float] = {}
        started = time.perf_counter()
        try:
            outcome = self._process(job, timings)
        except (MediaError, OSError) as e:
            outcome = ClipOutcome(state="failed", reason=str(e)[:400])
        except Exception as e:  # a bug must not stop the other clips
            log.exception("clip %d: unexpected error", job.clip_id)
            outcome = ClipOutcome(state="failed", reason=f"{type(e).__name__}: {e}"[:400])
        timings["total_s"] = round(time.perf_counter() - started, 2)
        outcome.timings = timings
        self._write_summary(job, outcome)
        shutil.rmtree(job.folder / "frames", ignore_errors=True)
        (job.folder / "audio.flac").unlink(missing_ok=True)
        return outcome

    # Steps ----------------------------------------------------------------------------
    def _process(self, job: ClipJob, timings: dict[str, float]) -> ClipOutcome:
        tools = self.cfg.tools
        clock = _Clock(timings)

        info = probe(tools.ffprobe, job.raw)
        frames = extract_keyframes(tools.ffmpeg, job.raw, job.folder / "frames")
        clock.mark("stills_s")

        # The facecam search and the transcription do not depend on each other.
        with ThreadPoolExecutor(max_workers=2) as pool:
            cam_future = pool.submit(self._facecam, [f.path for f in spread(frames, FACECAM_STILLS)])
            stt_future = pool.submit(self._transcribe, job, info.duration)
            cam = cam_future.result()
            transcript = stt_future.result()
        clock.mark("facecam_and_transcript_s")

        cost = transcript.cost_usd if transcript else 0.0
        lines = transcript.lines() if transcript else []
        words = transcript.words if transcript else ()
        facts = (
            f"Chat burst: {job.unique_chatters} different chatters within 10 seconds, about {job.z_peak:.0f} times "
            f"the channel's normal spread. In the raw footage the burst began at {job.onset_ts - job.raw_start:.0f} s "
            f"and peaked at {job.peak_ts - job.raw_start:.0f} s. Chat reacts a few seconds after the moment itself."
        )
        chat = list(job.chat_sample)

        review: Review | None = None
        reviewed = False
        if self.reviewer is None:
            review = unreviewed(info.duration, self.cfg.review, "No AI review: the Anthropic API key is not set.")
        elif not self.reviewer.budget.allows():
            review = unreviewed(info.duration, self.cfg.review, "No AI review: today's AI budget is spent.")
        else:
            try:
                screen = self.reviewer.screen(channel=job.channel.login, transcript_lines=lines, chat_sample=chat, facts=facts)
                cost += screen.cost_usd
                clock.mark("screen_s")
                if not screen.keep:
                    return ClipOutcome(state="screened_out", reason=screen.reason, cost_usd=cost,
                                       transcript_text=transcript.text if transcript else "")
                stills = [Still(f.t, _small_jpeg(f.path)) for f in spread(frames, self.cfg.review.frames)]
                campaign = job.campaign
                review = self.reviewer.review(
                    channel=job.channel.login, stills=stills, transcript_lines=lines, words=words,
                    chat_sample=chat, facts=facts, duration=info.duration,
                    brief=campaign.for_reviewer() if campaign else "",
                    limits=(campaign.min_s, campaign.max_s) if campaign else (0.0, 0.0),
                )
                cost += review.cost_usd
                reviewed = not review.refused
                clock.mark("review_s")
            except ReviewError as e:
                log.warning("clip %d: review failed (%s); making the clip without one", job.clip_id, e)
                review = unreviewed(info.duration, self.cfg.review, f"No AI review: {e}")

        if reviewed and not review.worth_posting:
            return ClipOutcome(state="rejected", review=review, reviewed=True, cost_usd=cost,
                               reason=review.what_happened, transcript_text=transcript.text if transcript else "")

        # When the camera is the whole picture (a Just Chatting or IRL scene) two panels would show the
        # same person twice, and any crop can cut off what they are showing. Those keep the whole frame.
        whole = cam is not None and cam.whole_frame
        layout = "wide" if whole else "stack" if cam is not None else "blur"
        handle = job.channel.handle or f"@{job.channel.login}"
        campaign = job.campaign
        # A campaign that asks for its own text on every clip gets it where the credit line goes.
        # One that supplies a banner graphic gets that there instead, and no text line under it.
        banner = Path(campaign.overlay_image) if campaign and campaign.overlay_image else None
        credit = campaign.overlay if campaign and campaign.overlay else f"{handle} on Twitch"
        ass = write_ass(
            job.folder / "clip.ass", words=list(words), clip_in=review.start_s, clip_out=review.end_s, layout=layout,
            title=review.hook_title, handle="" if banner else credit,
            disclosure=job.channel.disclosure or (campaign.disclosure if campaign else ""),
        )
        result = render(
            ffmpeg=tools.ffmpeg, data_root=self.cfg.data_root, raw=job.raw, ass=ass, out=job.folder / "clip.mp4",
            info=info, clip_in=review.start_s, clip_out=review.end_s,
            facecam=cam.crop if cam and not whole else None, whole=whole,
            hide_game=hides_game(review.flags, layout),
            encoder=self.encoder, banner=banner,
            banner_y=credit_y(layout, review.hook_title) + BANNER_DROP,
        )
        clock.mark("render_s")
        return ClipOutcome(state="rendered", out=result.path, layout=result.layout, review=review, reviewed=reviewed,
                           transcript_text=transcript.text if transcript else "", cost_usd=cost,
                           reason="" if reviewed else review.what_happened)

    def _facecam(self, stills: list[Path]) -> Facecam | None:
        try:
            return find_facecam(stills)
        except Exception:
            log.exception("facecam search failed; using the layout without one")
            return None

    def _transcribe(self, job: ClipJob, duration: float) -> Transcript | None:
        if self.transcriber is None:
            return None
        try:
            audio = extract_audio(self.cfg.tools.ffmpeg, job.raw, job.folder / "audio.flac")
            return self.transcriber.transcribe(audio, language=job.channel.language, duration=duration)
        except Exception as e:
            log.warning("clip %d: transcription failed (%s); the clip will have no captions", job.clip_id,
                        f"{type(e).__name__}: {e}"[:200])
            return None

    def _write_summary(self, job: ClipJob, outcome: ClipOutcome) -> None:
        summary = {
            "clip_id": job.clip_id,
            "moment_id": job.moment_id,
            "channel": job.channel.login,
            "state": outcome.state,
            "reason": outcome.reason,
            "reviewed": outcome.reviewed,
            "layout": outcome.layout,
            "file": outcome.out.name if outcome.out else None,
            "review": outcome.review.to_dict() if outcome.review else None,
            "transcript": outcome.transcript_text,
            "timings": outcome.timings,
            "cost_usd": round(outcome.cost_usd, 5),
        }
        try:
            (job.folder / "clip.json").write_text(json.dumps(summary, indent=1, ensure_ascii=False), encoding="utf-8")
        except OSError:
            log.exception("could not write clip.json for clip %d", job.clip_id)


class _Clock:
    """Records how long each step took."""

    def __init__(self, timings: dict[str, float]):
        self.timings = timings
        self.last = time.perf_counter()

    def mark(self, name: str) -> None:
        now = time.perf_counter()
        self.timings[name] = round(now - self.last, 2)
        self.last = now


def _small_jpeg(path: Path) -> bytes:
    image = cv2.imread(str(path))
    if image is None:
        raise MediaError(f"could not read still {path.name}")
    height, width = image.shape[:2]
    if width > STILL_WIDTH:
        image = cv2.resize(image, (STILL_WIDTH, round(height * STILL_WIDTH / width)), interpolation=cv2.INTER_AREA)
    ok, encoded = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 80])
    if not ok:
        raise MediaError(f"could not encode still {path.name}")
    return encoded.tobytes()
