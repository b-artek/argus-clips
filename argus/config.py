"""Settings from config.toml and secrets from .env.

Unknown keys are rejected so that a typo in config.toml fails loudly at start-up
instead of being silently ignored.
"""

from __future__ import annotations

import dataclasses
import os
import shutil
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = PROJECT_ROOT / "config.toml"
BASES = ("campaign", "public_invite", "none")


class ConfigError(Exception):
    """config.toml is wrong in a way the owner can fix."""


@dataclass(frozen=True)
class RecorderCfg:
    quality: str = "1080p60,1080p,720p60,best"
    segment_seconds: int = 4
    buffer_minutes: int = 11
    stall_seconds: int = 240
    offline_poll_seconds: int = 45
    # The most streams recorded at once (0 = no limit). When more of the listed channels are live,
    # the ones nearest the top of config.toml are recorded and the rest wait their turn.
    max_live: int = 0


@dataclass(frozen=True)
class DetectorCfg:
    window_s: int = 10
    baseline_s: int = 300
    baseline_exclude_s: int = 20
    warmup_s: int = 90
    z_trigger: float = 4.0
    ratio_trigger: float = 2.5
    min_unique: int = 8
    sustain_s: int = 2
    min_rate: float = 0.2
    end_z: float = 1.5
    end_quiet_s: int = 8
    max_moment_s: int = 60
    cooldown_s: int = 120
    max_per_hour: int = 6  # weak moments share this many an hour; strong ones may go up to twice it
    strong_at: float = 65.0  # a moment is strong when its strength (Moment.strength) is at least this
    raid_suppress_s: int = 60


@dataclass(frozen=True)
class CutCfg:
    delta_s: float = 6.0
    pre_roll_s: float = 20.0
    post_roll_s: float = 15.0
    min_s: float = 30.0
    max_s: float = 90.0


@dataclass(frozen=True)
class ReviewCfg:
    screen_model: str = "claude-haiku-5-5"
    review_model: str = "claude-opus-5-5"
    # Needed only when the Anthropic key covers several workspaces: the ID of the one to use.
    # ANTHROPIC_WORKSPACE_ID in .env does the same job and wins if both are set. It is not a secret.
    workspace_id: str = ""
    daily_cap_gbp: float = 4.0
    usd_per_gbp: float = 1.27
    frames: int = 8  # stills sent to the reviewer
    min_score: int = 7  # out of 10, for a clip to be made and sent to Telegram
    # To post with nobody looking, a clip needs more. On the review's scale a 7 is a real moment that is
    # ordinary for its game, and an 8 is one most viewers would enjoy. Reviews often score good clips
    # a 7, so config.toml sets both of these bars lower.
    auto_post_min_score: int = 8
    auto_post_confidence: float = 0.75
    # A clip one point under either bar above clears it when the review is at least this sure.
    # Above 1, as here, it never applies.
    near_miss_confidence: float = 1.1
    # True lets a clip the review marks cutscene_reaction (a cutscene or intro with the streamer
    # reacting) post by itself when the streamer's camera is in the picture. False: it waits for a
    # tap like any other flag. A bare cutscene or a big spoiler (cutscene_or_spoiler) always waits.
    cutscene_reactions_post: bool = False
    # Added to both AI prompts, for days when the general guidance is wrong for what is on (a launch).
    launch_note: str = ""
    clip_min_s: float = 12.0
    clip_max_s: float = 75.0
    unreviewed_s: float = 45.0  # length of a clip made without a review (no key, or budget spent)
    # With no review to be had, only strong moments are clipped, and no more than this many an hour
    # across every channel. Without the limit, five channels would send a hundred untitled clips a day.
    unreviewed_per_hour: int = 2

    def clears(self, score: int, confidence: float, bar: int) -> bool:
        """Does a review's score reach `bar`, counting a near miss the review is sure enough about?"""
        return score >= bar or (score == bar - 1 and confidence >= self.near_miss_confidence)


@dataclass(frozen=True)
class KeepCfg:
    """How long footage stays on disk (argus/cleanup.py). 0 means never deleted."""

    raw_days: float = 2.0  # raw footage, unless the clip made from it has been posted
    clip_days: float = 10.0  # finished clips, and everything else in a moment's folder


@dataclass(frozen=True)
class PostingCfg:
    """Limits on what an account posts with nobody looking (argus/gate.py)."""

    # The most posts one account makes by itself in any 24 hours. Posts made with the buttons count
    # towards it. 8 is a cautious number for new accounts, not a limit any platform has published.
    daily_cap: int = 8
    # The shortest time between two posts an account makes by itself. A clip that finishes sooner
    # waits its turn. Posts made with the buttons are not held to it, but start the clock again.
    min_gap_minutes: float = 20.0
    # A different daily limit for one platform, as { youtube = 8 }. A platform not named uses daily_cap.
    platform_caps: dict = field(default_factory=dict)
    # Warming up (argus/health.py). An account whose first post is less than warmup_days
    # old posts at most warmup_cap a day, spread over the day. 0 is off.
    warmup_cap: int = 0
    warmup_days: float = 7.0
    # An account whose last suppressed_posts posts all had under suppressed_views a day after going out
    # is rested for rest_hours, then warmed up again at 1 a day. 0 posts is off.
    suppressed_posts: int = 0
    suppressed_views: int = 20
    rest_hours: float = 48.0
    # The same clip goes to its other platforms this long apart, not all at once. 0 is off.
    cross_post_gap_minutes: float = 0.0
    # A clip still waiting in the queue this long after its moment is dropped: max_age_hours for a clip
    # the review scored under 8, max_age_hours_strong for 8 and up. 0 is off.
    max_age_hours: float = 0.0
    max_age_hours_strong: float = 0.0

    def cap_for(self, platform: str) -> int:
        return int(self.platform_caps.get(platform, self.daily_cap))


@dataclass(frozen=True)
class DashboardCfg:
    """The page for seeing and posting clips (argus/web)."""

    port: int = 8765
    # true = other devices on the home network may open it (e.g. a phone), and only with DASHBOARD_PASSWORD
    # from .env. Without a password it answers on this PC alone, whatever this says.
    open_to_network: bool = False
    enabled: bool = True


@dataclass(frozen=True)
class UsageCfg:
    """Allowances Argus warns about at 70% and 90% (argus/usage.py). 0 switches a warning off."""

    # The Anthropic credit loaded in all, in US dollars. Argus cannot see the balance: it compares
    # everything it has spent with this figure, so it has to be kept right by hand after a top-up.
    anthropic_credit_usd: float = 0.0
    # Groq's daily allowance of audio for the transcription model, in seconds.
    groq_audio_seconds_a_day: float = 0.0


POST_PLATFORMS = ("youtube", "instagram", "tiktok")


@dataclass(frozen=True)
class CampaignCfg:
    """A paid campaign's rules, as its brief gives them. A channel is tied to one with `campaign = "<name>"`."""

    name: str
    platforms: tuple[str, ...] = POST_PLATFORMS  # where the campaign accepts posts
    overlay: str = ""  # text the campaign wants on every clip; burned on in place of "@handle on Twitch"
    # A banner graphic the campaign wants on every clip (a PNG with transparency), shown where the
    # credit line goes and instead of it. A path relative to config.toml, or a full one.
    overlay_image: str = ""
    min_s: float = 0.0  # clip length the campaign accepts; 0 leaves the usual limit
    max_s: float = 0.0
    hashtags: tuple[str, ...] = ()  # always in the post text, before the review's own
    mentions: tuple[str, ...] = ()  # accounts the post text must tag, e.g. "@streamer"
    require_facecam: bool = False  # a clip where no facecam was found waits for a tap
    approve_first: bool = False  # the campaign approves each clip before it may be posted: never posts by itself
    disclosure: str = ""  # e.g. "Ad": burned on and put first in the post text
    # true = this campaign's TikTok posts also carry TikTok's own "Paid partnership" label. Off unless
    # switched on: it changes how the posts are labelled, and a brief may have a view on it.
    tiktok_paid_label: bool = False
    brief: str = ""  # anything else the brief asks for or forbids, in plain words, for the AI reviewer
    submit_note: str = ""  # shown with each posted link, e.g. "Submit within 30 minutes"
    # Total views your clips need before the campaign pays anything. Only shown in `python -m argus report`.
    min_views: int = 0
    # The campaign's submission page(s), where each posted link is submitted. The dashboard
    # and Telegram open them with the link ready to paste.
    submit_urls: tuple[str, ...] = ()

    def for_reviewer(self) -> str:
        """The rules as the AI reviewer is told them."""
        lines = [f"This clip is for the paid campaign \"{self.name}\"."]
        if self.min_s or self.max_s:
            low = f"at least {self.min_s:.0f}" if self.min_s else ""
            high = f"at most {self.max_s:.0f}" if self.max_s else ""
            lines.append(f"The campaign only accepts clips of {' and '.join(p for p in (low, high) if p)} seconds: "
                         "choose start_s and end_s inside that.")
        if self.require_facecam:
            lines.append("The streamer's facecam must be visible in the part you keep.")
        if self.brief:
            lines.append(self.brief.strip())
        return "\n".join(lines)


@dataclass(frozen=True)
class ChannelCfg:
    login: str
    platform: str = "twitch"
    handle: str = ""
    basis: str = "none"
    basis_note: str = ""
    campaign: str = ""
    disclosure: str = ""  # burned into the clip, e.g. "Ad", when the campaign requires it
    language: str = "en"  # spoken language, for captions
    enabled: bool = True
    record: bool = True  # false = read chat only (for tuning the detector); no video, no clips
    auto_post: bool = False
    never_post: bool = False  # true = clips from this channel cannot be posted at all, not even on a tap
    delta_s: float | None = None

    @property
    def key(self) -> str:
        return f"{self.platform}:{self.login}"


DEFAULT_PAGE = "Argus"  # the first set of accounts: every streamer not given a page of its own


@dataclass(frozen=True)
class PageCfg:
    """A set of accounts of its own.

    The streamers listed post here instead of on the Argus page, so they have their own daily limits.
    Each handle is the account's name as Zernio lists it. A platform whose handle is blank, or not
    connected in Zernio yet, posts to the Argus page instead.
    """
    name: str
    channels: tuple[str, ...] = ()
    tiktok: str = ""
    youtube: str = ""
    instagram: str = ""
    # The most posts a day for each of this page's own accounts, below [posting]'s limits; 0 means
    # those limits alone.
    daily_cap: int = 0

    def handle(self, platform: str) -> str:
        return norm_handle(getattr(self, platform, "") or "")


def norm_handle(handle: str) -> str:
    return str(handle or "").strip().lower().lstrip("@")


@dataclass(frozen=True)
class Tools:
    ffmpeg: str
    ffprobe: str
    streamlink: tuple[str, ...]  # full command prefix


@dataclass(frozen=True)
class Config:
    data_root: Path
    tools: Tools
    recorder: RecorderCfg = field(default_factory=RecorderCfg)
    detector: DetectorCfg = field(default_factory=DetectorCfg)
    cut: CutCfg = field(default_factory=CutCfg)
    review: ReviewCfg = field(default_factory=ReviewCfg)
    keep: KeepCfg = field(default_factory=KeepCfg)
    posting: PostingCfg = field(default_factory=PostingCfg)
    usage: UsageCfg = field(default_factory=UsageCfg)
    dashboard: DashboardCfg = field(default_factory=DashboardCfg)
    channels: tuple[ChannelCfg, ...] = ()
    campaigns: tuple[CampaignCfg, ...] = ()
    pages: tuple[PageCfg, ...] = ()

    def campaign_of(self, channel: ChannelCfg) -> CampaignCfg | None:
        """The rules of the campaign a channel is tied to, if that campaign has any written down."""
        if not channel.campaign:
            return None
        return next((c for c in self.campaigns if c.name == channel.campaign), None)

    # Derived folders ------------------------------------------------------
    @property
    def buffer_root(self) -> Path:
        return self.data_root / "buffer"

    @property
    def chat_root(self) -> Path:
        return self.data_root / "chat"

    @property
    def clips_root(self) -> Path:
        return self.data_root / "clips"

    @property
    def logs_root(self) -> Path:
        return self.data_root / "logs"

    @property
    def db_path(self) -> Path:
        return self.data_root / "argus.sqlite3"

    @property
    def status_path(self) -> Path:
        return self.data_root / "status.json"

    @property
    def inject_root(self) -> Path:
        return self.data_root / "inject"

    @property
    def stop_path(self) -> Path:
        """`python -m argus stop` creates this file; a running Argus sees it and finishes."""
        return self.data_root / "stop"

    def buffer_dir(self, channel: ChannelCfg) -> Path:
        return self.buffer_root / channel.platform / channel.login

    def enabled_channels(self) -> tuple[ChannelCfg, ...]:
        return tuple(c for c in self.channels if c.enabled)


def _build(cls, table: dict, where: str):
    """Make a dataclass from a TOML table, rejecting keys it does not have."""
    names = {f.name for f in dataclasses.fields(cls)}
    unknown = sorted(set(table) - names)
    if unknown:
        raise ConfigError(f"{where}: unknown setting(s) {', '.join(unknown)}. Allowed: {', '.join(sorted(names))}")
    try:
        return cls(**table)
    except TypeError as e:
        raise ConfigError(f"{where}: {e}") from None


def _find_tool(configured: str, name: str) -> str:
    if configured:
        if not Path(configured).exists():
            raise ConfigError(f"[tools] {name} points at {configured}, which does not exist")
        return configured
    found = shutil.which(name)
    if found:
        return found
    if sys.platform == "win32":
        # winget's portable packages are linked here; a shell opened before the install won't have it on PATH yet.
        links = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Links" / f"{name}.exe"
        if links.exists():
            return str(links)
        packages = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WinGet" / "Packages"
        if packages.exists():
            hits = sorted(packages.glob(f"Gyan.FFmpeg*/**/bin/{name}.exe"))
            if hits:
                return str(hits[-1])
    raise ConfigError(f"{name} was not found. Install it or set [tools] {name} in config.toml")


def _find_streamlink(configured: str) -> tuple[str, ...]:
    if configured:
        if not Path(configured).exists():
            raise ConfigError(f"[tools] streamlink points at {configured}, which does not exist")
        return (configured,)
    scripts = Path(sys.executable).parent
    for candidate in (scripts / "streamlink.exe", scripts / "streamlink"):
        if candidate.exists():
            return (str(candidate),)
    found = shutil.which("streamlink")
    if found:
        return (found,)
    raise ConfigError("streamlink was not found. Run: pip install streamlink")


def load_env(path: Path | None = None) -> None:
    """Read KEY=value lines from .env into the environment. Existing variables win. Values are never logged."""
    path = path or PROJECT_ROOT / ".env"
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key, value = key.strip(), value.strip().strip('"').strip("'")
        if key and value and key not in os.environ:
            os.environ[key] = value


def secret(name: str) -> str | None:
    """A secret from the environment, or None when it has not been filled in."""
    return os.environ.get(name) or None


def load_config(path: Path | None = None, *, resolve_tools: bool = True) -> Config:
    path = Path(path) if path else DEFAULT_CONFIG
    if not path.exists():
        raise ConfigError(f"{path} does not exist")
    try:
        raw = tomllib.loads(path.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as e:
        raise ConfigError(f"{path.name} is not valid TOML: {e}") from None

    allowed = {"paths", "tools", "recorder", "detector", "cut", "review", "keep", "posting", "usage", "dashboard", "channels",
               "campaigns", "pages"}
    unknown = sorted(set(raw) - allowed)
    if unknown:
        raise ConfigError(f"{path.name}: unknown section(s) {', '.join(unknown)}")

    campaigns: list[CampaignCfg] = []
    for i, table in enumerate(raw.get("campaigns", []), start=1):
        where = f"[[campaigns]] entry {i}"
        if not str(table.get("name", "")).strip():
            raise ConfigError(f"{where}: name is required")
        table = {key: tuple(value) if isinstance(value, list) else value for key, value in table.items()}
        campaign = _build(CampaignCfg, dict(table, name=str(table["name"]).strip()), where)
        bad = sorted(set(campaign.platforms) - set(POST_PLATFORMS))
        if bad:
            raise ConfigError(f"{where}: platforms may only hold {', '.join(POST_PLATFORMS)}, not {', '.join(bad)}")
        if campaign.min_s and campaign.max_s and campaign.min_s > campaign.max_s:
            raise ConfigError(f"{where}: min_s is larger than max_s")
        if campaign.overlay_image:
            image = Path(campaign.overlay_image)
            if not image.is_absolute():
                image = path.parent / image
            if not image.is_file():
                raise ConfigError(f"{where}: overlay_image {image} does not exist")
            campaign = dataclasses.replace(campaign, overlay_image=str(image.resolve()))
        if any(c.name == campaign.name for c in campaigns):
            raise ConfigError(f"{where}: the campaign \"{campaign.name}\" is listed twice")
        campaigns.append(campaign)

    paths = raw.get("paths", {})
    if set(paths) - {"data_root"}:
        raise ConfigError("[paths]: only data_root is allowed")
    data_root = Path(paths.get("data_root", "C:/argus-data"))

    tools_raw = raw.get("tools", {})
    if set(tools_raw) - {"ffmpeg", "ffprobe", "streamlink"}:
        raise ConfigError("[tools]: only ffmpeg, ffprobe and streamlink are allowed")
    if resolve_tools:
        tools = Tools(
            ffmpeg=_find_tool(tools_raw.get("ffmpeg", ""), "ffmpeg"),
            ffprobe=_find_tool(tools_raw.get("ffprobe", ""), "ffprobe"),
            streamlink=_find_streamlink(tools_raw.get("streamlink", "")),
        )
    else:
        tools = Tools(ffmpeg="ffmpeg", ffprobe="ffprobe", streamlink=("streamlink",))

    channels: list[ChannelCfg] = []
    seen: set[str] = set()
    for i, table in enumerate(raw.get("channels", []), start=1):
        where = f"[[channels]] entry {i}"
        if "login" not in table:
            raise ConfigError(f"{where}: login is required")
        table = dict(table, login=str(table["login"]).strip().lower().lstrip("@"))
        ch = _build(ChannelCfg, table, where)
        if ch.platform != "twitch":
            raise ConfigError(f"{where}: platform {ch.platform!r} is not supported yet (twitch only)")
        if ch.basis not in BASES:
            raise ConfigError(f"{where}: basis must be one of {', '.join(BASES)}")
        if ch.never_post and ch.auto_post:
            raise ConfigError(f"{where}: {ch.login} has both never_post and auto_post set to true. Pick one")
        if ch.campaign and campaigns and not any(c.name == ch.campaign for c in campaigns):
            # Only checked once rules are written down, so a campaign can still be just a label.
            names = ", ".join(f'"{c.name}"' for c in campaigns)
            raise ConfigError(f"{where}: campaign \"{ch.campaign}\" has no [[campaigns]] entry. Written down: {names}")
        if ch.key in seen:
            raise ConfigError(f"{where}: {ch.login} is listed twice")
        seen.add(ch.key)
        channels.append(ch)

    pages: list[PageCfg] = []
    paged: dict[str, str] = {}
    handles: dict[tuple[str, str], str] = {}
    logins = {ch.login for ch in channels}
    for i, table in enumerate(raw.get("pages", []), start=1):
        where = f"[[pages]] entry {i}"
        if not str(table.get("name", "")).strip():
            raise ConfigError(f"{where}: name is required")
        names = tuple(str(c).strip().lower().lstrip("@") for c in table.get("channels", []))
        page = _build(PageCfg, dict(table, name=str(table["name"]).strip(), channels=names), where)
        if isinstance(page.daily_cap, bool) or not isinstance(page.daily_cap, int) or page.daily_cap < 0:
            raise ConfigError(f"{where}: daily_cap must be a whole number, 0 (none of its own) or more")
        if page.name.lower() == DEFAULT_PAGE.lower() or any(p.name.lower() == page.name.lower() for p in pages):
            raise ConfigError(f"{where}: the page name \"{page.name}\" is taken")
        for login in names:
            if login not in logins:
                raise ConfigError(f"{where}: {login} is not in [[channels]]")
            if login in paged:
                raise ConfigError(f"{where}: {login} is already on the page \"{paged[login]}\". A streamer has one page")
            paged[login] = page.name
        for platform in ("tiktok", "youtube", "instagram"):
            handle = page.handle(platform)
            if handle and (platform, handle) in handles:
                raise ConfigError(f"{where}: {platform} account {handle} is already the page \"{handles[platform, handle]}\"")
            if handle:
                handles[platform, handle] = page.name
        pages.append(page)

    keep = _build(KeepCfg, raw.get("keep", {}), "[keep]")
    for name in ("raw_days", "clip_days"):
        value = getattr(keep, name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ConfigError(f"[keep]: {name} must be a number of days, 0 or more (0 = never delete)")
    if keep.raw_days and keep.clip_days and keep.raw_days > keep.clip_days:
        raise ConfigError("[keep]: raw_days is larger than clip_days, but everything in a clip's folder goes at clip_days")

    posting = _build(PostingCfg, raw.get("posting", {}), "[posting]")
    if isinstance(posting.daily_cap, bool) or not isinstance(posting.daily_cap, int) or posting.daily_cap < 1:
        raise ConfigError("[posting]: daily_cap must be a whole number, 1 or more")
    gap = posting.min_gap_minutes
    if isinstance(gap, bool) or not isinstance(gap, (int, float)) or gap < 1:
        raise ConfigError("[posting]: min_gap_minutes must be a number of minutes, 1 or more")
    caps = posting.platform_caps
    if not isinstance(caps, dict) or any(
            name not in ("youtube", "instagram", "tiktok") or isinstance(cap, bool) or not isinstance(cap, int) or cap < 1
            for name, cap in caps.items()):
        raise ConfigError("[posting]: platform_caps must look like { youtube = 8 }: a platform (youtube, instagram "
                          "or tiktok) and a whole number, 1 or more")
    for name in ("warmup_cap", "suppressed_posts", "suppressed_views"):
        value = getattr(posting, name)
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ConfigError(f"[posting]: {name} must be a whole number, 0 or more")
    for name in ("warmup_days", "rest_hours", "cross_post_gap_minutes", "max_age_hours", "max_age_hours_strong"):
        value = getattr(posting, name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ConfigError(f"[posting]: {name} must be a number, 0 or more")

    usage = _build(UsageCfg, raw.get("usage", {}), "[usage]")
    dashboard = _build(DashboardCfg, raw.get("dashboard", {}), "[dashboard]")
    if isinstance(dashboard.port, bool) or not isinstance(dashboard.port, int) or not 1024 <= dashboard.port <= 65535:
        raise ConfigError("[dashboard]: port must be a whole number from 1024 to 65535")
    for name in ("anthropic_credit_usd", "groq_audio_seconds_a_day"):
        value = getattr(usage, name)
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
            raise ConfigError(f"[usage]: {name} must be a number, 0 or more (0 = no warning)")

    return Config(
        data_root=data_root,
        tools=tools,
        recorder=_build(RecorderCfg, raw.get("recorder", {}), "[recorder]"),
        detector=_build(DetectorCfg, raw.get("detector", {}), "[detector]"),
        cut=_build(CutCfg, raw.get("cut", {}), "[cut]"),
        review=_build(ReviewCfg, raw.get("review", {}), "[review]"),
        keep=keep,
        posting=posting,
        usage=usage,
        dashboard=dashboard,
        channels=tuple(channels),
        campaigns=tuple(campaigns),
        pages=tuple(pages),
    )
