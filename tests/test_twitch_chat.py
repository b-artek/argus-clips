from argus.chatlog import ChatLog, make_hasher, read_chat_log
from argus.events import ChatEvent
from argus.sources.twitch_chat import count_emotes, parse_line, to_event

PRIVMSG = (
    "@badge-info=;badges=;color=#FF0000;display-name=Someone;emotes=25:0-4,12-16/1902:6-10;first-msg=0;"
    "id=abc;mod=0;room-id=1;subscriber=0;tmi-sent-ts=1700000000000;turbo=0;user-id=4242;user-type= "
    ":someone!someone@someone.tmi.twitch.tv PRIVMSG #TheChannel :Kappa Keepo Kappa that was: wild\r\n"
)


def hasher(user_id: str) -> str:
    return f"h{user_id}"


def test_parse_privmsg():
    msg = parse_line(PRIVMSG)
    assert msg.command == "PRIVMSG"
    assert msg.prefix == "someone!someone@someone.tmi.twitch.tv"
    assert msg.params == ["#TheChannel", "Kappa Keepo Kappa that was: wild"]
    assert msg.tags["user-id"] == "4242"
    assert msg.tags["user-type"] == ""


def test_parse_server_lines():
    ping = parse_line("PING :tmi.twitch.tv\r\n")
    assert (ping.command, ping.params) == ("PING", ["tmi.twitch.tv"])
    welcome = parse_line(":tmi.twitch.tv 001 justinfan123 :Welcome, GLHF!")
    assert (welcome.command, welcome.params) == ("001", ["justinfan123", "Welcome, GLHF!"])
    join = parse_line(":justinfan123!justinfan123@justinfan123.tmi.twitch.tv JOIN #somechannel")
    assert (join.command, join.params) == ("JOIN", ["#somechannel"])
    assert parse_line("\r\n") is None


def test_count_emotes():
    assert count_emotes("") == 0
    assert count_emotes("25:0-4") == 1
    assert count_emotes("25:0-4,12-16/1902:6-10") == 3


def test_message_becomes_an_event_with_a_hashed_user():
    ev = to_event(parse_line(PRIVMSG), 123.5, hasher)
    assert ev == ChatEvent(ts=123.5, channel="thechannel", user="h4242", text="Kappa Keepo Kappa that was: wild", emotes=3)


def test_action_messages_are_unwrapped():
    line = "@user-id=7 :a!a@a.tmi.twitch.tv PRIVMSG #c :\x01ACTION dances\x01"
    assert to_event(parse_line(line), 1.0, hasher).text == "dances"


def test_bots_are_dropped():
    line = "@user-id=9 :nightbot!nightbot@nightbot.tmi.twitch.tv PRIVMSG #c :Follow the socials!"
    assert to_event(parse_line(line), 1.0, hasher) is None


def test_raid_notice():
    line = "@msg-id=raid;msg-param-viewerCount=812;login=raider :tmi.twitch.tv USERNOTICE #c"
    ev = to_event(parse_line(line), 5.0, hasher)
    assert (ev.kind, ev.channel, ev.text) == ("raid", "c", "raid of 812")


def test_other_commands_are_ignored():
    assert to_event(parse_line(":tmi.twitch.tv ROOMSTATE #c"), 1.0, hasher) is None
    assert to_event(parse_line("@msg-id=sub :tmi.twitch.tv USERNOTICE #c :thanks"), 1.0, hasher) is None


def test_chat_log_round_trip_and_cleanup(tmp_path):
    log = ChatLog(tmp_path / "chat")
    day = 86400.0
    now = 1_800_000_000.0
    old = ChatEvent(ts=now - 20 * day, channel="c", user="h1", text="old news")
    events = [
        ChatEvent(ts=now, channel="c", user="h1", text="hello 😭", emotes=2),
        ChatEvent(ts=now + 1, channel="c", user="", text="raid of 5", kind="raid"),
    ]
    for ev in (old, *events):
        log.write(ev)
    log.close()
    files = sorted((tmp_path / "chat" / "c").glob("*.jsonl"))
    assert len(files) == 2
    assert read_chat_log(files[-1]) == events
    assert log.clean(now=now) == 1  # the 20-day-old file goes
    assert len(list((tmp_path / "chat" / "c").glob("*.jsonl"))) == 1


def test_hasher_is_stable_and_hides_the_id(tmp_path):
    first = make_hasher(tmp_path)
    second = make_hasher(tmp_path)  # reads the same salt back
    assert first("4242") == second("4242")
    assert first("4242") != first("4243")
    assert "4242" not in first("4242")
