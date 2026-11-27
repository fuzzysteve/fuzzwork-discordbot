"""giveaway-cli against a scratch SQLite DB (DATABASE_URL is pointed at it by the
db_url fixture). Interactive questionary paths aren't covered — every command here is
run with the flags that skip the prompts."""

import pytest
from click.testing import CliRunner
from sqlalchemy import select

from fuzzworkbot.db import STATUS_ACTIVE, STATUS_FINISHED, Giveaway, GiveawayCode, Prize, RoleReaction
from fuzzworkbot_cli import cli


@pytest.fixture(autouse=True)
def no_discord(monkeypatch):
    monkeypatch.setattr(cli, "_resolve_username", lambda user_id, token, cache: f"user{user_id}")


@pytest.fixture
def run(session_factory):
    runner = CliRunner()

    def _run(*args, ok=True):
        result = runner.invoke(cli.main, list(args))
        assert (result.exit_code == 0) == ok, result.output
        return result

    return _run


def _codes(session_factory):
    with session_factory() as session:
        return {c.code: c for c in session.scalars(select(GiveawayCode))}


def test_prize_add_and_reject_duplicate(run, session_factory):
    run("prize", "add", "--name", "PLEX x2", "--description", "")
    result = run("prize", "add", "--name", "PLEX x2", "--description", "", ok=False)
    assert "already exists" in result.output
    with session_factory() as session:
        prize = session.scalar(select(Prize))
    assert prize.name == "PLEX x2" and prize.description is None


def test_prize_list_shows_reserved_codes(run, make_prize, make_giveaway):
    prize_id = make_prize(name="PLEX", codes=["A", "B", "C"])
    make_giveaway(prize_id, status=STATUS_ACTIVE, winner_count=2)
    assert "3 unused (1 available, 2 reserved by running giveaways)" in run("prize", "list").output


def test_codes_load_skips_blanks_and_duplicates(run, session_factory, make_prize, tmp_path):
    make_prize(name="PLEX", codes=["A"])
    codes_file = tmp_path / "codes.txt"
    codes_file.write_text("A\n B \n\nC\nC\n")

    result = run("codes", "load", "PLEX", "--file", str(codes_file))

    assert "Loaded 2 new code(s)" in result.output and "2 duplicate(s)" in result.output
    assert set(_codes(session_factory)) == {"A", "B", "C"}


def test_codes_load_unknown_prize(run, tmp_path):
    codes_file = tmp_path / "codes.txt"
    codes_file.write_text("A\n")
    run("codes", "load", "Nope", "--file", str(codes_file), ok=False)


def test_import_csv(run, session_factory, make_prize, tmp_path):
    make_prize(name="PLEX", codes=["A"])
    csv_file = tmp_path / "import.csv"
    csv_file.write_text(
        "Code,PRIZE,Given\n"
        "A,PLEX,\n"  # duplicate of existing
        "B,PLEX,\n"
        "C,PLEX,yes\n"  # already given out
        "D,Skin,\n"  # new prize
        ",Skin,\n"  # blank code
    )

    result = run("codes", "import-csv", str(csv_file))

    assert "Imported 2 code(s) across 2 prize(s) (1 new prize(s) created, 1 duplicate code(s) skipped, " \
           "1 already-given row(s) skipped)." in result.output
    codes = _codes(session_factory)
    assert set(codes) == {"A", "B", "D"}


def test_import_csv_requires_columns(run, tmp_path):
    csv_file = tmp_path / "bad.csv"
    csv_file.write_text("name,value\nx,y\n")
    assert "must have 'prize' and 'code'" in run("codes", "import-csv", str(csv_file), ok=False).output


@pytest.mark.parametrize(
    "flags, message",
    [
        (["--for", "0"], "not 0"),
        (["--for", "5", "--note", "x"], "exactly one"),
        (["--note", "  "], "can't be blank"),
    ],
)
def test_redeem_validates_target(run, make_prize, flags, message):
    make_prize(name="PLEX", codes=["A"])
    assert message in run("codes", "redeem", "PLEX", *flags, ok=False).output


def test_redeem_with_note_marks_code_used(run, session_factory, make_prize):
    make_prize(name="PLEX", codes=["A"])

    result = run("codes", "redeem", "PLEX", "--note", "forum: JohnDoe")

    assert "Redeemed 'PLEX' code for forum: JohnDoe: A" in result.output
    code = _codes(session_factory)["A"]
    assert code.assigned_at is not None
    assert code.assigned_note == "forum: JohnDoe" and code.assigned_to_discord_id is None
    assert "No unused codes left" in run("codes", "redeem", "PLEX", "--note", "again", ok=False).output


def test_redeem_random_only_uses_active_prizes(run, session_factory, make_prize):
    make_prize(name="Old", codes=["X"], active=False)
    make_prize(name="PLEX", codes=["A"])

    run("codes", "redeem-random", "--for", "123")

    codes = _codes(session_factory)
    assert codes["A"].assigned_to_discord_id == 123
    assert codes["X"].assigned_at is None
    run("codes", "redeem-random", "--for", "123", ok=False)


def test_codes_list_status(run, make_prize):
    make_prize(name="PLEX", codes=["A", "B", "C"])
    run("codes", "redeem", "PLEX", "--note", "forum guy")
    run("codes", "redeem", "PLEX", "--for", "77")
    lines = run("codes", "list", "PLEX").output.splitlines()
    assert sum("unused" in line for line in lines) == 1
    assert any("given to forum guy" in line for line in lines)
    assert any("given to 77 (user77)" in line for line in lines)


def test_giveaway_random_creates_pending_giveaway(run, session_factory, make_prize):
    make_prize(name="PLEX", codes=["A", "B"])

    run("giveaway", "random", "--winners", "2", "--channel-id", "42", "--duration-hours", "6")

    with session_factory() as session:
        giveaway = session.scalar(select(Giveaway))
    assert (giveaway.winner_count, giveaway.channel_id, giveaway.duration_hours) == (2, 42, 6)
    assert giveaway.guild_id == 1000  # GUILD_ID from config


def test_giveaway_random_respects_capacity(run, session_factory, make_prize, make_giveaway):
    prize_id = make_prize(name="PLEX", codes=["A", "B"])
    make_giveaway(prize_id, status=STATUS_ACTIVE, winner_count=2)
    make_prize(name="Old", codes=["X", "Y"], active=False)

    result = run("giveaway", "random", "--winners", "1", ok=False)

    assert "Nothing created" in result.output
    with session_factory() as session:
        assert len(session.scalars(select(Giveaway)).all()) == 1


def test_giveaway_random_rechecks_capacity_under_lock(run, session_factory, make_prize, make_giveaway, monkeypatch):
    # Simulate a race: another giveaway claims the prize's only code between the
    # unlocked eligibility scan and the locked insert.
    prize_id = make_prize(name="PLEX", codes=["A"])

    def choose_then_race(eligible_ids):
        make_giveaway(prize_id, winner_count=1)
        return eligible_ids[0]

    monkeypatch.setattr(cli.random, "choice", choose_then_race)

    assert "no longer has 1 available code(s)" in run("giveaway", "random", ok=False).output
    with session_factory() as session:
        assert len(session.scalars(select(Giveaway)).all()) == 1


def test_giveaway_random_only_if_idle(run, session_factory, make_prize, make_giveaway):
    prize_id = make_prize(name="PLEX", codes=["A", "B", "C"])
    make_giveaway(prize_id, status=STATUS_ACTIVE, channel_id=42)
    make_giveaway(prize_id, status=STATUS_FINISHED, channel_id=43)

    result = run("giveaway", "random", "--only-if-idle", "--channel-id", "42")
    assert "Nothing created" in result.output
    with session_factory() as session:
        assert len(session.scalars(select(Giveaway)).all()) == 2

    # A finished giveaway doesn't count as running, so channel 43 gets a new one.
    run("giveaway", "random", "--only-if-idle", "--channel-id", "43")
    with session_factory() as session:
        assert len(session.scalars(select(Giveaway).where(Giveaway.channel_id == 43)).all()) == 2


def test_giveaway_winners(run, session_factory, make_prize, make_giveaway):
    from fuzzworkbot.db import GiveawayWinner, now_utc

    prize_id = make_prize(name="PLEX", codes=["A"])
    giveaway_id = make_giveaway(prize_id, status=STATUS_FINISHED, winner_count=2)
    with session_factory.begin() as session:
        code_id = session.scalar(select(GiveawayCode.id))
        session.add(GiveawayWinner(giveaway_id=giveaway_id, discord_id=10, code_id=code_id, drawn_at=now_utc()))
        session.add(GiveawayWinner(giveaway_id=giveaway_id, discord_id=11, code_id=None, drawn_at=now_utc()))

    output = run("giveaway", "winners", str(giveaway_id)).output

    assert "10 (user10): A" in output
    assert "11 (user11): [NO CODE — deliver manually]" in output
    run("giveaway", "winners", "999", ok=False)


def test_role_menu_add_update_list_remove(run, session_factory):
    base = ["role-menu", "add", "--guild-id", "1", "--channel-id", "2", "--message-id", "3", "--emoji", "👍"]
    assert "Added" in run(*base, "--role-id", "4").output
    assert "Updated" in run(*base, "--role-id", "5").output
    # A different emoji on the same message is its own mapping.
    run(*base[:-1], "🎉", "--role-id", "6")

    with session_factory() as session:
        mappings = {r.emoji: r.role_id for r in session.scalars(select(RoleReaction))}
    assert mappings == {"👍": 5, "🎉": 6}
    assert "👍 -> role 5" in run("role-menu", "list").output

    run("role-menu", "remove", "--message-id", "3", "--emoji", "👍")
    run("role-menu", "remove", "--message-id", "3", "--emoji", "👍", ok=False)


# --- giveaway queue --------------------------------------------------------------


def _queue(session_factory):
    from fuzzworkbot.db import QueuedGiveaway

    with session_factory() as session:
        return [(q.prize_id, q.winner_count) for q in session.scalars(select(QueuedGiveaway).order_by(QueuedGiveaway.id))]


def test_giveaway_queue_add_list_remove_clear(run, session_factory, make_prize):
    from fuzzworkbot.db import QueuedGiveaway

    plex = make_prize(name="PLEX", codes=["A", "B", "C"])
    skin = make_prize(name="Skin", codes=["X"])
    assert "Queue is empty" in run("giveaway", "queue", "list").output

    run("giveaway", "queue", "add", "PLEX", "--winners", "2")
    output = run("giveaway", "queue", "add", "Skin").output
    assert "1. #" in output and "PLEX (2 winner(s))" in output and "2. #" in output and "Skin (default winners)" in output
    assert _queue(session_factory) == [(plex, 2), (skin, None)]

    with session_factory() as session:
        first_id = session.scalar(select(QueuedGiveaway.id).order_by(QueuedGiveaway.id))
    run("giveaway", "queue", "remove", str(first_id))
    assert _queue(session_factory) == [(skin, None)]
    run("giveaway", "queue", "remove", str(first_id), ok=False)

    assert "Cleared 1" in run("giveaway", "queue", "clear").output
    assert _queue(session_factory) == []


def test_giveaway_queue_add_counts_already_queued(run, session_factory, make_prize):
    make_prize(name="PLEX", codes=["A", "B"])
    make_prize(name="Old", codes=["X"], active=False)
    run("giveaway", "queue", "add", "PLEX")
    run("giveaway", "queue", "add", "PLEX")
    # Two codes, two queued: a third can't be covered.
    assert "2 already queued" in run("giveaway", "queue", "add", "PLEX", ok=False).output
    assert "inactive" in run("giveaway", "queue", "add", "Old", ok=False).output
    run("giveaway", "queue", "add", "Nope", ok=False)
    assert len(_queue(session_factory)) == 2


def test_giveaway_random_uses_queue_in_order(run, session_factory, make_prize, monkeypatch):
    make_prize(name="PLEX", codes=["A", "B", "C"])
    skin = make_prize(name="Skin", codes=["X", "Y"])
    plex2 = make_prize(name="PLEX2", codes=["Z"])
    run("giveaway", "queue", "add", "Skin", "--winners", "2")
    run("giveaway", "queue", "add", "PLEX2")
    monkeypatch.setattr(cli.random, "choice", lambda ids: pytest.fail("should not pick at random"))

    assert "created for 'Skin'" in run("giveaway", "random").output
    assert "created for 'PLEX2'" in run("giveaway", "random").output

    with session_factory() as session:
        made = [(g.prize_id, g.winner_count) for g in session.scalars(select(Giveaway).order_by(Giveaway.id))]
    assert made == [(skin, 2), (plex2, 1)]
    assert _queue(session_factory) == []


def test_giveaway_random_skips_queued_that_cant_run(run, session_factory, make_prize, make_giveaway):
    skin = make_prize(name="Skin", codes=["X"])
    plex = make_prize(name="PLEX", codes=["A"])
    run("giveaway", "queue", "add", "Skin")
    run("giveaway", "queue", "add", "PLEX")
    make_giveaway(skin, status=STATUS_ACTIVE)  # uses up Skin's only code after it was queued

    result = run("giveaway", "random")

    assert "Skipping queued" in result.output and "created for 'PLEX'" in result.output
    assert _queue(session_factory) == [(skin, None)]  # kept for a later run


def test_giveaway_random_falls_back_to_random_when_queue_cant_run(run, session_factory, make_prize, make_giveaway):
    skin = make_prize(name="Skin", codes=["X"])
    make_prize(name="PLEX", codes=["A"])
    run("giveaway", "queue", "add", "Skin")
    make_giveaway(skin, status=STATUS_ACTIVE)

    assert "Random giveaway queued for 'PLEX'" in run("giveaway", "random").output
    assert _queue(session_factory) == [(skin, None)]


def test_giveaway_random_avoids_recent_prizes(run, session_factory, make_prize, make_giveaway, monkeypatch):
    plex = make_prize(name="PLEX", codes=["A"])
    skin = make_prize(name="Skin", codes=["X"])
    fresh = make_prize(name="Fresh", codes=["F"])
    make_giveaway(skin, status=STATUS_FINISHED)
    make_giveaway(plex, status=STATUS_FINISHED)
    make_giveaway(fresh, status="cancelled")  # cancelled: nothing was given out
    seen = []
    monkeypatch.setattr(cli.random, "choice", lambda ids: seen.append(ids) or ids[0])

    run("giveaway", "random", "--avoid-recent", "10")
    assert seen[-1] == [fresh]

    # Fresh's code is now reserved, and both remaining prizes are recent: falls back to
    # the least recently used one (Skin, used before PLEX) rather than any of them.
    run("giveaway", "random", "--avoid-recent", "10")
    assert seen[-1] == [skin]


def test_giveaway_random_avoid_recent_window(run, session_factory, make_prize, make_giveaway, monkeypatch):
    old = make_prize(name="Old", codes=["A"])
    new = make_prize(name="New", codes=["B"])
    make_giveaway(old, status=STATUS_FINISHED)
    make_giveaway(new, status=STATUS_FINISHED)
    seen = []
    monkeypatch.setattr(cli.random, "choice", lambda ids: seen.append(ids) or ids[0])

    run("giveaway", "random")  # default: only the very last giveaway (New) is avoided
    assert seen[-1] == [old]


def test_giveaway_random_reuses_last_prize_if_only_one(run, session_factory, make_prize, make_giveaway):
    plex = make_prize(name="PLEX", codes=["A", "B"])
    make_giveaway(plex, status=STATUS_FINISHED)

    assert "Random giveaway queued for 'PLEX'" in run("giveaway", "random").output


def test_giveaway_random_avoid_recent_off(run, make_prize, make_giveaway, monkeypatch):
    plex = make_prize(name="PLEX", codes=["A"])
    skin = make_prize(name="Skin", codes=["X"])
    make_giveaway(plex, status=STATUS_FINISHED)
    seen = []
    monkeypatch.setattr(cli.random, "choice", lambda ids: seen.append(ids) or ids[0])

    run("giveaway", "random", "--avoid-recent", "0")
    assert sorted(seen[-1]) == sorted([plex, skin])


@pytest.mark.parametrize("option", ["--winners", "--duration-hours", "--channel-id"])
def test_giveaway_random_rejects_non_positive(run, session_factory, make_prize, option):
    make_prize(name="PLEX", codes=["A"])
    run("giveaway", "random", option, "0", ok=False)
    with session_factory() as session:
        assert session.scalar(select(Giveaway)) is None


@pytest.mark.parametrize("value, ok", [("24", True), (" 3 ", True), ("0", False), ("-1", False), ("abc", False), ("", False)])
def test_positive_int_validator(value, ok):
    assert (cli._positive_int(value) is True) == ok


def test_giveaway_list_shows_scheduled_and_cancelled(run, make_prize, make_giveaway):
    import datetime

    from fuzzworkbot.db import STATUS_CANCELLED

    prize_id = make_prize(name="PLEX", codes=["A", "B"])
    make_giveaway(prize_id, starts_at=datetime.datetime(2026, 11, 21, 18, 0))
    make_giveaway(prize_id, status=STATUS_CANCELLED)

    output = run("giveaway", "list").output
    assert "scheduled for 2026-11-21 18:00:00 UTC" in output
    assert "cancelled, no winners drawn" in output


@pytest.mark.parametrize("value, ok", [("", True), ("   ", True), ("2099-01-01 00:00", False), ("soon", False)])
def test_valid_start_time(value, ok):
    # 2099 is > 90 days ahead, so it's rejected too.
    assert (cli._valid_start_time(value) is True) == ok


def test_prize_list_hides_empty_unless_all(run, session_factory, make_prize, make_giveaway):
    make_prize(name="PLEX", codes=["A"])
    make_prize(name="Empty", codes=[])
    all_reserved = make_prize(name="Reserved", codes=["R"])
    make_giveaway(all_reserved, winner_count=1)

    output = run("prize", "list").output
    assert "PLEX" in output and "Reserved" in output and "Empty" not in output
    assert "(1 prize(s) with no codes left hidden; --all to show them)" in output

    output = run("prize", "list", "--all").output
    assert "Empty" in output and "hidden" not in output


def test_giveaway_entrants_kick_unkick(run, session_factory, make_prize, make_giveaway):
    from fuzzworkbot.db import GiveawayEntry, now_utc

    giveaway_id = make_giveaway(make_prize(name="PLEX", codes=["A"]), status=STATUS_ACTIVE, message_id=1, entry_mode="button")
    with session_factory.begin() as session:
        session.add(GiveawayEntry(giveaway_id=giveaway_id, discord_id=10, entered_at=now_utc()))
        session.add(GiveawayEntry(giveaway_id=giveaway_id, discord_id=11, entered_at=now_utc()))

    output = run("giveaway", "entrants").output  # latest by default
    assert f"Giveaway {giveaway_id} — PLEX (active" in output and "2 entrant(s)" in output
    assert "user10" in output and "user11" in output

    assert f"Removed 11 (user11) from giveaway #{giveaway_id}" in run("giveaway", "kick", "11", "--reason", "alt").output
    output = run("giveaway", "entrants", str(giveaway_id)).output
    assert "1 entrant(s)" in output and "Kicked:" in output and "user11" in output and "— alt" in output
    assert "already kicked" in run("giveaway", "kick", "11", ok=False).output

    assert "can enter giveaway" in run("giveaway", "unkick", "11", "--giveaway", str(giveaway_id)).output
    assert "isn't kicked" in run("giveaway", "unkick", "11", ok=False).output
    run("giveaway", "kick", "0", ok=False)  # not a real Discord ID
    run("giveaway", "entrants", "999", ok=False)
