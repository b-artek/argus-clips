"""A paid campaign's rules: read from config.toml, told to the reviewer, and held to at the gate and in the post."""

import dataclasses

import pytest
from test_feed import PASSED, FakeFeed, make
from test_pipeline import answer, fake_reviewer, reply
from test_post import FakePoster

from argus.config import CampaignCfg, ChannelCfg, ConfigError, ReviewCfg, load_config
from argus.gate import clip_gate
from argus.post.base import FAILED, POSTED
from argus.posting import Posting, post_text

RULES = CampaignCfg(
    name="Example Campaign", platforms=("tiktok", "instagram"), overlay="Twitch.tv/streamer", min_s=15, max_s=60,
    hashtags=("ExampleClips", "#exampletag"), mentions=("streamer", "@sponsor"), require_facecam=True, disclosure="Ad",
    brief="No clips of other streamers. No music over the top.", submit_note="Submit within 30 minutes of posting.",
)
CHANNEL = ChannelCfg(login="streamer", handle="@streamer", basis="campaign", auto_post=True, campaign="Example Campaign")

TOML = """
[[campaigns]]
name = "Example Campaign"
platforms = ["tiktok", "instagram"]
overlay = "Twitch.tv/streamer"
min_s = 15
max_s = 60
hashtags = ["ExampleClips", "exampletag"]
mentions = ["@streamer"]
require_facecam = true

[[channels]]
login = "streamer"
basis = "campaign"
campaign = "Example Campaign"

[[channels]]
login = "bigname"
"""


def load(tmp_path, text: str):
    path = tmp_path / "config.toml"
    path.write_text(text, encoding="utf-8")
    return load_config(path, resolve_tools=False)


# Reading the rules ------------------------------------------------------------------------
def test_campaign_rules_are_read_and_tied_to_their_channels(tmp_path):
    cfg = load(tmp_path, TOML)
    (campaign,) = cfg.campaigns
    assert campaign.platforms == ("tiktok", "instagram") and campaign.hashtags == ("ExampleClips", "exampletag")
    assert campaign.max_s == 60 and campaign.require_facecam
    streamer, bigname = cfg.channels
    assert cfg.campaign_of(streamer) is campaign and cfg.campaign_of(bigname) is None


@pytest.mark.parametrize("change, message", [
    (('platforms = ["tiktok", "instagram"]', 'platforms = ["tiktok", "myspace"]'), "myspace"),
    (("min_s = 15", "min_s = 90"), "min_s is larger than max_s"),
    (('campaign = "Example Campaign"', 'campaign = "Example Campaign Typo"'), 'has no [[campaigns]] entry'),
    (('overlay = "Twitch.tv/streamer"', 'overlya = "Twitch.tv/streamer"'), "overlya"),
    (('name = "Example Campaign"', 'name = ""'), "name is required"),
])
def test_mistakes_in_the_rules_stop_argus_at_start_up(tmp_path, change, message):
    with pytest.raises(ConfigError, match=message.replace("[", r"\[").replace("]", r"\]")):
        load(tmp_path, TOML.replace(*change))


def test_a_campaign_can_be_just_a_label_while_no_rules_are_written_down(tmp_path):
    cfg = load(tmp_path, '[[channels]]\nlogin = "streamer"\ncampaign = "Not joined yet"\n')
    assert cfg.campaign_of(cfg.channels[0]) is None


def test_the_same_campaign_cannot_be_listed_twice(tmp_path):
    with pytest.raises(ConfigError, match="listed twice"):
        load(tmp_path, TOML + '\n[[campaigns]]\nname = "Example Campaign"\n')


# Telling the reviewer, and holding its answer to the limits -----------------------------------
def test_the_reviewer_is_told_the_rules():
    told = RULES.for_reviewer()
    assert 'paid campaign "Example Campaign"' in told
    assert "at least 15 and at most 60 seconds" in told
    assert "facecam must be visible" in told and "No music over the top." in told
    assert "at most 45 seconds" in CampaignCfg(name="x", max_s=45).for_reviewer()
    assert "seconds" not in CampaignCfg(name="x").for_reviewer()


def test_a_campaigns_length_limit_overrules_the_model(tmp_path):
    # The model picks 5 s to 95 s of 100 s. Normally that is cut to the usual 75 s; this campaign takes 60.
    long_cut = answer(start_s=5.0, end_s=95.0)
    reviewer, _, beta, db = fake_reviewer(tmp_path, beta=[reply(long_cut), reply(long_cut)])
    kwargs = dict(channel="c", stills=[], transcript_lines=[], words=(), chat_sample=[], facts="", duration=100.0)
    usual = reviewer.review(**kwargs)
    held = reviewer.review(**kwargs, brief=RULES.for_reviewer(), limits=(RULES.min_s, RULES.max_s))
    assert usual.end_s - usual.start_s == 75.0
    assert (held.start_s, held.end_s) == (35.0, 95.0)  # the ending is kept
    assert "Campaign rules for this channel" in beta.calls[1]["messages"][0]["content"][-1]["text"]
    db.close()


# A banner graphic the campaign supplies ---------------------------------------------------------
def test_a_banner_graphic_must_exist_and_is_found_next_to_the_settings(tmp_path):
    with pytest.raises(ConfigError, match="does not exist"):
        load(tmp_path, TOML.replace("require_facecam = true", 'overlay_image = "banner.png"'))
    (tmp_path / "banner.png").write_bytes(b"png")
    cfg = load(tmp_path, TOML.replace("require_facecam = true", 'overlay_image = "banner.png"'))
    assert cfg.campaigns[0].overlay_image == str((tmp_path / "banner.png").resolve())  # a full path from then on


def test_the_banner_goes_where_the_credit_line_would_be():
    from test_pipeline import INFO

    from argus.pipeline.captions import build_ass, credit_y
    from argus.pipeline.facecam import Rect
    from argus.pipeline.render import filtergraph

    plain, _ = filtergraph(INFO, Rect(0, 382, 344, 204), "clip.ass")
    assert "[1:v]" not in plain and "overlay=x=(W-w)/2" not in plain
    for facecam in (Rect(0, 382, 344, 204), None):  # both layouts
        graph, _ = filtergraph(INFO, facecam, "clip.ass", banner_y=796)
        assert "[1:v]scale=w='min(760,iw*124/ih)':h=-2" in graph  # one height for every banner, never too wide
        assert "[captioned][banner]overlay=x=(W-w)/2:y=796-h/2" in graph
        assert graph.count("[v]") == 1 and graph.rstrip().endswith("[a]")  # still one picture and one sound out

    # Under a two-line title the line sits lower than under none, and with a banner there is no text line at all.
    assert credit_y("stack", "He clutches the 1v3 with a pistol") > credit_y("stack") == 686
    with_text = build_ass(words=[], clip_in=0, clip_out=10, layout="stack", title="A title", handle="twitch.tv/streamer")
    without = build_ass(words=[], clip_in=0, clip_out=10, layout="stack", title="A title", handle="")
    assert ",Handle," in with_text and ",Handle," not in without


# At the gate ---------------------------------------------------------------------------------
def gate(**changes):
    args = dict(channel=CHANNEL, review=PASSED, reviewed=True, cfg=ReviewCfg(), campaign=RULES, layout="stack")
    return clip_gate(**{**args, **changes})


def test_a_campaign_clip_that_keeps_the_rules_posts_by_itself():
    assert gate().auto


def test_a_campaign_clip_that_breaks_a_rule_waits_and_says_which():
    no_cam = gate(layout="blur")
    assert not no_cam.auto and "needs the facecam" in no_cam.reasons[0]
    too_long = gate(review=dataclasses.replace(PASSED, start_s=0, end_s=75))
    assert not too_long.auto and "75 seconds long and the campaign takes 60 at most" in too_long.reasons[0]
    too_short = gate(review=dataclasses.replace(PASSED, start_s=0, end_s=10))
    assert not too_short.auto and "wants 15 at least" in too_short.reasons[0]
    assert gate(campaign=None, layout="blur").auto  # with no campaign, a clip without a facecam is fine


def test_a_campaign_that_approves_drafts_first_never_posts_by_itself():
    held = gate(campaign=dataclasses.replace(RULES, approve_first=True))
    assert not held.auto and "approves each clip before it is posted" in held.reasons[0]


# In the post ---------------------------------------------------------------------------------
def test_the_post_text_carries_what_the_campaign_asks_for():
    title, caption, tags = post_text(PASSED, CHANNEL, RULES)
    first, credit, hashtags = caption.splitlines()
    assert title == "He drove off the bridge"
    assert first == "the timing"  # the hook first: the clip itself carries the Ad label
    assert credit == "Twitch.tv/streamer @streamer @sponsor"  # the campaign's own line, then the accounts to tag
    assert hashtags == "#exampleclips #exampletag #ad" and tags == ("exampleclips", "exampletag", "ad")  # theirs first, #ad last


def test_a_channels_own_label_wins_and_tags_are_capped():
    labelled = dataclasses.replace(CHANNEL, disclosure="Paid partnership")
    assert post_text(PASSED, labelled, RULES)[1].startswith("the timing\n")
    many = dataclasses.replace(RULES, hashtags=tuple(f"tag{n}" for n in range(12)))
    assert post_text(PASSED, CHANNEL, many)[2] == ("tag0", "tag1", "tag2", "tag3", "ad")  # five, #ad never the one cut


def test_a_cutscene_reaction_says_spoiler_before_anything_else_in_the_post_text():
    # Cutscene reactions may post by themselves during a launch, so the post says what it is.
    reaction = dataclasses.replace(PASSED, flags=("cutscene_reaction",))
    plain = ChannelCfg(login="streamer")
    assert post_text(reaction, plain)[1].startswith("Spoiler: the timing\n")
    assert post_text(reaction, CHANNEL, RULES)[1].startswith("Spoiler: the timing\n")
    assert not post_text(PASSED, plain)[1].startswith("Spoiler")
    said = dataclasses.replace(reaction, caption="SPOILER: he loses it at the opening")
    assert post_text(said, plain)[1].lower().count("spoiler") == 1  # not said twice
    assert post_text(reaction, plain)[0] == "He drove off the bridge"  # the title is left alone


def test_a_campaign_clip_only_goes_where_the_campaign_takes_posts(tmp_path):
    feed = FakeFeed()
    argus, db, clip = make(tmp_path, feed, CHANNEL)
    poster = FakePoster()
    posting = Posting(db, poster, campaigns={"streamer": RULES})
    posting.connect()
    clip_id = clip("a")
    assert posting.waiting(clip_id) == ["instagram", "tiktok"]  # YouTube is connected, but the campaign does not take it
    refused = posting.send(clip_id, "youtube", CHANNEL, mode="tap", seen_by_owner=True)
    assert refused.status == FAILED and 'does not take posts on YouTube Shorts' in refused.error and poster.requests == []
    assert posting.send(clip_id, "instagram", CHANNEL, mode="auto").status == POSTED
    assert poster.requests[0].caption.splitlines()[0] == "the timing"
    db.close()


def test_tiktoks_paid_partnership_label_is_only_set_for_a_campaign_that_asks_for_it(tmp_path):
    from test_post import request

    from argus.post.zernio import build_body

    # Off unless the campaign switches it on: it changes how the owner's posts are labelled.
    plain = build_body(request(tmp_path, "tiktok", seen_by_owner=True), "u")
    assert "commercialContentType" not in plain["tiktokSettings"]
    paid = build_body(request(tmp_path, "tiktok", seen_by_owner=True, paid_partnership=True), "u")
    assert paid["tiktokSettings"]["commercialContentType"] == "brand_content"
    assert paid["tiktokSettings"]["privacy_level"] == "PUBLIC_TO_EVERYONE"  # TikTok refuses the label on a private post
    draft = build_body(request(tmp_path, "tiktok", seen_by_owner=True, paid_partnership=True, private=True), "u")
    assert "commercialContentType" not in draft["tiktokSettings"]  # a test draft is not a paid post
    for platform in ("youtube", "instagram"):  # the other platforms have no such field here
        assert "commercialContentType" not in str(build_body(request(tmp_path, platform, paid_partnership=True), "u"))

    feed = FakeFeed()
    argus, db, clip = make(tmp_path, feed, CHANNEL)
    for rules, expected in ((RULES, False), (dataclasses.replace(RULES, tiktok_paid_label=True), True)):
        poster = FakePoster()
        posting = Posting(db, poster, campaigns={"streamer": rules})
        posting.connect()
        assert posting.send(clip("paid" if expected else "plain"), "tiktok", CHANNEL, mode="tap", seen_by_owner=True).status == POSTED
        assert poster.requests[0].paid_partnership is expected
    db.close()
