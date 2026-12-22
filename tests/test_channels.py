"""Hermetic unit tests for ``packages/wolfeden/channels.py`` (wp-m2a.2, Phase 1).

Every test writes only under pytest's ``tmp_path`` and passes it explicitly as
``projects_dir``; the shared sandbox in ``tests/_isolation.py`` guarantees that
live ``~/.wolfepack`` / ``~/.claude`` state is never read or mutated.
"""

import json
import os
import pathlib
import re
import sys
import threading

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
WOLFEDEN_DIR = ROOT / "packages" / "wolfeden"
if str(WOLFEDEN_DIR) not in sys.path:
    sys.path.insert(0, str(WOLFEDEN_DIR))
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from tests._isolation import install_test_sandbox, is_under_live_home_state  # noqa: E402

install_test_sandbox()

import channels  # noqa: E402
import plugin_contracts as pc  # noqa: E402

PROJECT = "proj-a"
TS_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$")
MSG_ID_RE = re.compile(r"^cmsg_\d{14}_\d{5}$")

AGENT_ROOK = {
    "kind": "agent", "handle": "rook", "display_name": "Rook",
    "emoji": "\U0001f43a", "thread_id": "t-rook", "role": "beta",
}
HUMAN_DION = {
    "kind": "human", "handle": "dion", "display_name": "Dion",
    "thread_id": "t-dion", "role": "human",
}
PUP_SABLE = {
    "kind": "agent", "handle": "sable", "display_name": "Sable",
    "thread_id": "t-sable", "role": "pup",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


@pytest.fixture()
def pdir(tmp_path):
    return tmp_path / "projects"


def ch_dir_for(pdir):
    return pdir / PROJECT / "channels"


def read_index(pdir):
    return json.loads((ch_dir_for(pdir) / "index.json").read_text(encoding="utf-8"))


def read_jsonl(pdir, channel_id):
    path = ch_dir_for(pdir) / f"{channel_id}.jsonl"
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").split("\n")
        if line.strip()
    ]


def read_cursors(pdir):
    path = ch_dir_for(pdir) / "cursors.json"
    if not path.is_file():
        return {}
    return json.loads(path.read_text(encoding="utf-8"))


def append_raw_line(pdir, channel_id, seq):
    """Simulate a crash: append a JSONL line the index never learned about."""
    path = ch_dir_for(pdir) / f"{channel_id}.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps({"seq": seq, "id": f"cmsg_x_{seq:05d}", "body": "ghost"}) + "\n"
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)


def make_resolver(table=None):
    table = table or {}

    def resolve(handle, project_id):
        if handle in table:
            return dict(table[handle])
        return {"status": "unknown_handle", "reason": f"no thread for @{handle}"}

    return resolve


BETA_RESOLVER = make_resolver({"beta": {"status": "ok", "target_thread_id": "t-beta"}})


def make_wake_fn(capture=None, ok=True, status="delivered", reason=None):
    def wake_fn(*, target_thread_id, prompt, channel, message, hop_count):
        if capture is not None:
            capture.append({
                "target_thread_id": target_thread_id,
                "prompt": prompt,
                "channel_id": channel.get("id"),
                "seq": message.get("seq"),
                "hop_count": hop_count,
            })
        if ok:
            return {"ok": True, "status": status}
        out = {"ok": False, "status": status}
        if reason is not None:
            out["reason"] = reason
        return out

    return wake_fn


def seed_custom(pdir, slug="research-lab", **kwargs):
    kwargs.setdefault("title", "Research Lab")
    return channels.create_custom_channel(PROJECT, slug=slug, projects_dir=pdir, **kwargs)


def post(pdir, cid, body, author=AGENT_ROOK, **kwargs):
    kwargs.setdefault("projects_dir", pdir)
    return channels.post_message(PROJECT, cid, body=body, author=author, **kwargs)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------


def test_den_project_id_convention():
    assert channels.DEN_PROJECT_ID == "den"


def test_broadcast_handles():
    assert {"all", "everyone", "here", "channel", "pack", "team"} <= set(channels.BROADCAST_HANDLES)


# ---------------------------------------------------------------------------
# System channel seeding (spec §1.2, §2.1)
# ---------------------------------------------------------------------------


def test_system_channels_seeded_idempotently(pdir):
    first = channels.ensure_system_channels(PROJECT, projects_dir=pdir)
    assert [c["id"] for c in first] == ["ch_sys_ops_pulse", "ch_sys_deploys"]
    second = channels.ensure_system_channels(PROJECT, projects_dir=pdir)
    assert [c["id"] for c in second] == [c["id"] for c in first]
    for rec in second:
        assert rec["kind"] == "system"
        assert rec["created_by"] == "system"
        assert rec["status"] == "active"
        assert rec["wake_policy"]["allow_agent_mentions"] is False
        assert rec["last_seq"] == 0
    index = read_index(pdir)
    assert index["schema"] == channels.INDEX_SCHEMA
    assert set(index["channels"]) == {"ch_sys_ops_pulse", "ch_sys_deploys"}


def test_system_channel_fields(pdir):
    recs = channels.ensure_system_channels(PROJECT, projects_dir=pdir)
    ops, deploys = recs
    assert ops["slug"] == "ops-pulse"
    assert ops["display_name"] == "#ops-pulse"
    assert ops["title"] == "Ops & Pulse"
    assert "Pulse" in ops["topic"]
    assert deploys["slug"] == "deploys"
    assert deploys["display_name"] == "#deploys"
    for rec in recs:
        assert rec["project_id"] == PROJECT
        assert rec["initiative_id"] is None
        assert rec["archived_at"] is None
        assert TS_RE.match(rec["created_at"])


def test_ensure_system_channels_returns_copies(pdir):
    recs = channels.ensure_system_channels(PROJECT, projects_dir=pdir)
    recs[0]["title"] = "tampered"
    again = channels.ensure_system_channels(PROJECT, projects_dir=pdir)
    assert again[0]["title"] == "Ops & Pulse"


# ---------------------------------------------------------------------------
# Initiative lifecycle (spec §2.2)
# ---------------------------------------------------------------------------

EPIC = {"id": "wp-m2a", "title": "Channels", "status": "open", "issue_type": "epic", "labels": ["initiative"]}


def test_initiative_channel_created_with_kickoff_line(pdir):
    rec = channels.ensure_initiative_channel(PROJECT, EPIC, projects_dir=pdir)
    assert rec["id"] == "ch_init_wp-m2a"
    assert rec["slug"] == "init-wp-m2a"
    assert rec["kind"] == "initiative"
    assert rec["initiative_id"] == "wp-m2a"
    assert rec["title"] == "Channels"
    assert rec["display_name"] == "#init-wp-m2a"
    assert rec["last_seq"] == 1
    lines = read_jsonl(pdir, "ch_init_wp-m2a")
    assert len(lines) == 1
    line = lines[0]
    assert line["kind"] == "system"
    assert line["body"] == "Channel provisioned for Initiative wp-m2a: Channels"
    assert line["author"]["display_name"] == "System"
    assert line["author"]["handle"] == "system"
    assert line["seq"] == 1
    assert MSG_ID_RE.match(line["id"])


def test_initiative_epic_id_folding(pdir):
    rec = channels.ensure_initiative_channel(
        PROJECT, {"id": "WP M2A!!", "title": "T", "status": "open"}, projects_dir=pdir,
    )
    assert rec["id"] == channels._validate_channel_id(rec["id"])
    assert rec["slug"].startswith("init-")
    assert channels._validate_slug(rec["slug"]) == rec["slug"]


def test_initiative_title_sync_appends_no_line(pdir):
    channels.ensure_initiative_channel(PROJECT, EPIC, projects_dir=pdir)
    renamed = dict(EPIC, title="Channels v2")
    rec = channels.ensure_initiative_channel(PROJECT, renamed, projects_dir=pdir)
    assert rec["title"] == "Channels v2"
    assert rec["last_seq"] == 1
    assert len(read_jsonl(pdir, "ch_init_wp-m2a")) == 1


def test_initiative_close_archives_with_summary_line(pdir):
    channels.ensure_initiative_channel(PROJECT, EPIC, projects_dir=pdir)
    closed = channels.ensure_initiative_channel(PROJECT, dict(EPIC, status="closed"), projects_dir=pdir)
    assert closed["status"] == "archived"
    assert TS_RE.match(closed["archived_at"])
    lines = read_jsonl(pdir, "ch_init_wp-m2a")
    assert len(lines) == 2
    assert lines[1]["kind"] == "summary"
    assert lines[1]["body"] == "Initiative wp-m2a closed — archiving channel."
    # Second close is a no-op: no duplicate summary line.
    again = channels.ensure_initiative_channel(PROJECT, dict(EPIC, status="closed"), projects_dir=pdir)
    assert again["status"] == "archived"
    assert len(read_jsonl(pdir, "ch_init_wp-m2a")) == 2


def test_initiative_reopen_restores_channel(pdir):
    channels.ensure_initiative_channel(PROJECT, EPIC, projects_dir=pdir)
    channels.ensure_initiative_channel(PROJECT, dict(EPIC, status="closed"), projects_dir=pdir)
    reopened = channels.ensure_initiative_channel(PROJECT, dict(EPIC, status="in_progress"), projects_dir=pdir)
    assert reopened["status"] == "active"
    assert reopened["archived_at"] is None
    lines = read_jsonl(pdir, "ch_init_wp-m2a")
    assert lines[-1]["body"] == "Initiative reopened — channel restored"
    assert lines[-1]["kind"] == "system"


def test_initiative_channel_missing_id_or_bad_shape(pdir):
    with pytest.raises(channels.ChannelError):
        channels.ensure_initiative_channel(PROJECT, {"title": "no id"}, projects_dir=pdir)
    with pytest.raises(channels.ChannelError):
        channels.ensure_initiative_channel(PROJECT, "not-a-dict", projects_dir=pdir)
    with pytest.raises(channels.ChannelError):
        channels.ensure_initiative_channel(PROJECT, {"id": "!!!", "title": "T"}, projects_dir=pdir)


def test_sync_initiative_channels_filters_and_orders(pdir):
    epics = [
        {"id": "ep-plain", "title": "Plain", "issue_type": "task", "labels": ["initiative"]},
        {"id": "ep-no-label", "title": "No label", "issue_type": "epic", "labels": ["bug"]},
        {"id": "ep-Initiative", "title": "Mixed case", "issue_type": "epic", "labels": ["Initiative"]},
        {"id": "ep-str-labels", "title": "String labels", "issue_type": "epic", "labels": "initiative"},
    ]
    recs = channels.sync_initiative_channels(PROJECT, epics, projects_dir=pdir)
    assert [r["initiative_id"] for r in recs] == ["ep-Initiative", "ep-str-labels"]
    listed = channels.list_channels(PROJECT, projects_dir=pdir)
    ids = {c["id"] for c in listed["channels"]}
    assert ids == {
        "ch_sys_ops_pulse", "ch_sys_deploys", "ch_init_ep-initiative", "ch_init_ep-str-labels",
    }
    with pytest.raises(channels.ChannelError):
        channels.sync_initiative_channels(PROJECT, "not-a-list", projects_dir=pdir)


# ---------------------------------------------------------------------------
# Custom channels (spec §2.3)
# ---------------------------------------------------------------------------


def test_create_custom_channel_defaults(pdir):
    rec = seed_custom(pdir)
    assert rec["id"] == "ch_research_lab"
    assert rec["slug"] == "research-lab"
    assert rec["kind"] == "custom"
    assert rec["created_by"] == "human"
    assert rec["wake_policy"]["allow_agent_mentions"] is True
    assert rec["wake_policy"]["max_hops"] == 2
    assert rec["last_seq"] == 0
    assert not read_jsonl(pdir, "ch_research_lab")


def test_create_custom_channel_case_insensitive_slug(pdir):
    rec = seed_custom(pdir, slug="Research-Lab")
    assert rec["slug"] == "research-lab"
    with pytest.raises(channels.ChannelConflictError):
        seed_custom(pdir, slug="RESEARCH-LAB")


def test_duplicate_slug_conflict(pdir):
    seed_custom(pdir, slug="alpha")
    with pytest.raises(channels.ChannelConflictError):
        seed_custom(pdir, slug="alpha", title="Alpha two")


def test_reserved_slugs_rejected(pdir):
    for slug in ("ops-pulse", "deploys", "init-anything", "init-x"):
        with pytest.raises(channels.ChannelConflictError):
            seed_custom(pdir, slug=slug)


def test_invalid_slugs_rejected(pdir):
    for slug in ("Bad Slug", "a", "under_score", "", "up!", "-lead"):
        with pytest.raises(channels.ChannelError):
            seed_custom(pdir, slug=slug)


def test_empty_title_rejected(pdir):
    with pytest.raises(channels.ChannelError):
        channels.create_custom_channel(PROJECT, slug="alpha", title="   ", projects_dir=pdir)


def test_pinned_summary_and_topic_capped(pdir):
    rec = seed_custom(pdir, pinned_summary="x" * 400, topic="t")
    assert len(rec["pinned_summary"]) == channels.MAX_PINNED_SUMMARY_CHARS


# ---------------------------------------------------------------------------
# list / get / update / archive
# ---------------------------------------------------------------------------


def test_list_channels_seeds_and_groups_by_kind(pdir):
    channels.ensure_initiative_channel(PROJECT, EPIC, projects_dir=pdir)
    seed_custom(pdir, slug="alpha")
    result = channels.list_channels(PROJECT, projects_dir=pdir)
    kinds = [c["kind"] for c in result["channels"]]
    assert kinds == ["system", "system", "initiative", "custom"]
    assert result["unread_by_channel"] == {}
    assert len(result["channels"]) == 4


def test_list_channels_filters(pdir):
    channels.ensure_initiative_channel(PROJECT, EPIC, projects_dir=pdir)
    seed_custom(pdir)
    only_system = channels.list_channels(PROJECT, kind="system", projects_dir=pdir)
    assert {c["kind"] for c in only_system["channels"]} == {"system"}
    only_custom = channels.list_channels(PROJECT, kind="custom", projects_dir=pdir)
    assert [c["slug"] for c in only_custom["channels"]] == ["research-lab"]
    with pytest.raises(channels.ChannelError):
        channels.list_channels(PROJECT, kind="bogus", projects_dir=pdir)
    archived = channels.archive_channel(PROJECT, "ch_research_lab", projects_dir=pdir)
    assert archived["status"] == "archived"
    default = channels.list_channels(PROJECT, projects_dir=pdir)
    assert "ch_research_lab" not in {c["id"] for c in default["channels"]}
    with_archived = channels.list_channels(PROJECT, include_archived=True, projects_dir=pdir)
    assert "ch_research_lab" in {c["id"] for c in with_archived["channels"]}


def test_list_channels_unread_counts(pdir):
    channels.ensure_system_channels(PROJECT, projects_dir=pdir)
    channels.append_system_event(PROJECT, "ch_sys_ops_pulse", kind="pulse_event", body="sweep 1", projects_dir=pdir)
    channels.append_system_event(PROJECT, "ch_sys_ops_pulse", kind="pulse_event", body="sweep 2", projects_dir=pdir)
    result = channels.list_channels(PROJECT, thread_id="t-reader", projects_dir=pdir)
    assert result["unread_by_channel"]["ch_sys_ops_pulse"] == 2
    assert result["unread_by_channel"]["ch_sys_deploys"] == 0
    marked = channels.mark_read(PROJECT, "ch_sys_ops_pulse", thread_id="t-reader", seq=1, projects_dir=pdir)
    assert marked["last_read_seq"] == 1
    result2 = channels.list_channels(PROJECT, thread_id="t-reader", projects_dir=pdir)
    assert result2["unread_by_channel"]["ch_sys_ops_pulse"] == 1


def test_get_channel_pure_read_does_not_seed(pdir):
    assert channels.get_channel(PROJECT, "ch_sys_ops_pulse", projects_dir=pdir) is None
    assert not ch_dir_for(pdir).exists()
    seed_custom(pdir)
    rec = channels.get_channel(PROJECT, "ch_research_lab", projects_dir=pdir)
    assert rec is not None and rec["slug"] == "research-lab"
    rec["title"] = "tampered"
    assert channels.get_channel(PROJECT, "ch_research_lab", projects_dir=pdir)["title"] == "Research Lab"
    assert channels.get_channel(PROJECT, "ch_missing_x", projects_dir=pdir) is None


def test_update_channel_allowed_keys(pdir):
    seed_custom(pdir)
    updated = channels.update_channel(
        PROJECT, "ch_research_lab",
        {"title": "Renamed", "topic": "deep work", "pinned_summary": "p" * 400,
         "wake_policy": {"max_hops": 99, "cooldown_sec": -5, "allow_agent_mentions": False}},
        projects_dir=pdir,
    )
    assert updated["title"] == "Renamed"
    assert updated["topic"] == "deep work"
    assert len(updated["pinned_summary"]) == channels.MAX_PINNED_SUMMARY_CHARS
    policy = updated["wake_policy"]
    assert policy["max_hops"] == 10          # clamped to upper bound
    assert policy["cooldown_sec"] == 0       # clamped to lower bound
    assert policy["allow_agent_mentions"] is False
    assert policy["max_delta_messages"] == channels.DELTA_MAX_MESSAGES  # untouched
    with pytest.raises(channels.ChannelError):
        channels.update_channel(PROJECT, "ch_research_lab", {"bogus": 1}, projects_dir=pdir)
    with pytest.raises(channels.ChannelError):
        channels.update_channel(PROJECT, "ch_research_lab", {}, projects_dir=pdir)
    with pytest.raises(channels.ChannelError):
        channels.update_channel(PROJECT, "ch_research_lab", {"title": "  "}, projects_dir=pdir)
    with pytest.raises(channels.ChannelError):
        channels.update_channel(
            PROJECT, "ch_research_lab", {"wake_policy": {"nope": 1}}, projects_dir=pdir,
        )
    with pytest.raises(channels.ChannelNotFoundError):
        channels.update_channel(PROJECT, "ch_missing_x", {"title": "T"}, projects_dir=pdir)


def test_archive_custom_channel_log_lines_and_idempotency(pdir):
    seed_custom(pdir)
    rec = channels.archive_channel(
        PROJECT, "ch_research_lab", reason="dup", actor="wolve", projects_dir=pdir,
    )
    assert rec["status"] == "archived"
    assert TS_RE.match(rec["archived_at"])
    lines = read_jsonl(pdir, "ch_research_lab")
    assert len(lines) == 1
    assert lines[0]["kind"] == "summary"
    assert lines[0]["body"] == "Channel #research-lab archived by wolve: dup"
    again = channels.archive_channel(PROJECT, "ch_research_lab", projects_dir=pdir)
    assert again["status"] == "archived"
    assert len(read_jsonl(pdir, "ch_research_lab")) == 1  # idempotent no-op
    restored = channels.archive_channel(PROJECT, "ch_research_lab", archived=False, projects_dir=pdir)
    assert restored["status"] == "active"
    assert restored["archived_at"] is None
    lines2 = read_jsonl(pdir, "ch_research_lab")
    assert len(lines2) == 2
    assert lines2[1]["kind"] == "system"
    assert lines2[1]["body"] == "Channel #research-lab restored by human"


def test_archive_system_channel_refused(pdir):
    channels.ensure_system_channels(PROJECT, projects_dir=pdir)
    with pytest.raises(channels.ChannelError, match="system channels cannot be archived"):
        channels.archive_channel(PROJECT, "ch_sys_ops_pulse", projects_dir=pdir)
    with pytest.raises(channels.ChannelNotFoundError):
        channels.archive_channel(PROJECT, "ch_missing_x", projects_dir=pdir)


# ---------------------------------------------------------------------------
# Posting messages (spec §1.3, §3)
# ---------------------------------------------------------------------------


def _seed_channel(pdir, cid="ch_research_lab", slug="research-lab"):
    seed_custom(pdir, slug=slug)
    return cid


def test_post_message_record_shape(pdir):
    cid = _seed_channel(pdir)
    result = post(pdir, cid, "  hello @beta  ", refs="wp-1")
    msg = result["message"]
    assert result["ok"] is True
    assert result["deduped"] is False
    assert msg["seq"] == 1
    assert msg["kind"] == "note"
    assert msg["body"] == "hello @beta"  # stripped
    assert msg["channel_id"] == cid
    assert msg["project_id"] == PROJECT
    assert msg["mentions"] == ["beta"]
    assert msg["refs"] == ["wp-1"]
    assert msg["hop_count"] == 0
    assert msg["author"]["handle"] == "rook"
    assert msg["author"]["display_name"] == "Rook"
    assert TS_RE.match(msg["ts"])
    assert MSG_ID_RE.match(msg["id"])
    chan = result["channel"]
    assert chan["last_seq"] == 1
    assert chan["last_message_preview"] == "Rook: hello @beta"
    assert TS_RE.match(chan["last_message_at"])
    # Returned records are deep copies: mutating them cannot corrupt the store.
    msg["body"] = "tampered"
    chan["title"] = "tampered"
    fresh = channels.get_channel(PROJECT, cid, projects_dir=pdir)
    assert fresh["title"] == "Research Lab"
    assert read_jsonl(pdir, cid)[0]["body"] == "hello @beta"


def test_post_message_validation(pdir):
    cid = _seed_channel(pdir)
    with pytest.raises(channels.ChannelError):
        post(pdir, cid, "   ")
    with pytest.raises(channels.ChannelError):
        post(pdir, cid, "x" * (channels.MAX_BODY_BYTES + 1))
    with pytest.raises(channels.ChannelError):
        post(pdir, cid, "ok", kind="bogus")
    with pytest.raises(channels.ChannelNotFoundError):
        post(pdir, "ch_missing_x", "hello")
    with pytest.raises(channels.ChannelError):
        post(pdir, cid, "ok", author="not-a-dict")
    with pytest.raises(channels.ChannelError):
        post(pdir, cid, "ok", refs=42)
    with pytest.raises(channels.ChannelError):
        post(pdir, cid, "ok", meta=[1, 2])
    with pytest.raises(channels.ChannelError):
        post(pdir, cid, "ok", hop_count=True)
    # refs: deduped, capped, coerced from a bare string
    big = post(pdir, cid, "refs", refs=[f"r{i}" for i in range(30)])
    assert len(big["message"]["refs"]) == channels.MAX_REFS
    dup = post(pdir, cid, "refs", refs=["a", "a", " b "])
    assert dup["message"]["refs"] == ["a", "b"]
    # hop_count coercion: negative clamps to 0, numeric string accepted
    hop = post(pdir, cid, "hop", hop_count=-3)
    assert hop["message"]["hop_count"] == 0
    hop2 = post(pdir, cid, "hop", hop_count="2")
    assert hop2["message"]["hop_count"] == 2


def test_post_message_seq_monotonic_and_ids(pdir):
    cid = _seed_channel(pdir)
    for i in range(5):
        res = post(pdir, cid, f"msg {i}")
        assert res["message"]["seq"] == i + 1
        assert res["message"]["id"].endswith(f"_{i + 1:05d}")
    seqs = [m["seq"] for m in channels.list_messages(PROJECT, cid, projects_dir=pdir)["messages"]]
    assert seqs == [1, 2, 3, 4, 5]


def test_list_messages_filters_and_pagination(pdir):
    cid = _seed_channel(pdir)
    for i in range(10):
        post(pdir, cid, f"note {i}")
    channels.append_system_event(PROJECT, "ch_sys_ops_pulse", kind="summary", body="x", projects_dir=pdir)
    full = channels.list_messages(PROJECT, cid, projects_dir=pdir)
    assert len(full["messages"]) == 10
    assert full["has_more"] is False
    assert full["last_seq"] == 10
    since = channels.list_messages(PROJECT, cid, since_seq=7, projects_dir=pdir)
    assert [m["seq"] for m in since["messages"]] == [8, 9, 10]
    before = channels.list_messages(PROJECT, cid, before_seq=3, projects_dir=pdir)
    assert [m["seq"] for m in before["messages"]] == [1, 2]
    window = channels.list_messages(PROJECT, cid, since_seq=2, before_seq=6, projects_dir=pdir)
    assert [m["seq"] for m in window["messages"]] == [3, 4, 5]
    paged = channels.list_messages(PROJECT, cid, limit=4, projects_dir=pdir)
    assert [m["seq"] for m in paged["messages"]] == [7, 8, 9, 10]
    assert paged["has_more"] is True
    clamped_low = channels.list_messages(PROJECT, cid, limit=0, projects_dir=pdir)
    assert len(clamped_low["messages"]) == 1
    clamped_high = channels.list_messages(PROJECT, cid, limit=9999, projects_dir=pdir)
    assert len(clamped_high["messages"]) == 10
    with pytest.raises(channels.ChannelError):
        channels.list_messages(PROJECT, cid, limit="abc", projects_dir=pdir)
    with pytest.raises(channels.ChannelError):
        channels.list_messages(PROJECT, cid, kind="bogus", projects_dir=pdir)
    with pytest.raises(channels.ChannelNotFoundError):
        channels.list_messages(PROJECT, "ch_missing_x", projects_dir=pdir)
    with pytest.raises(channels.ChannelError):
        channels.list_messages(PROJECT, cid, since_seq=True, projects_dir=pdir)


def test_list_messages_skips_corrupt_lines(pdir):
    cid = _seed_channel(pdir)
    post(pdir, cid, "good one")
    path = ch_dir_for(pdir) / f"{cid}.jsonl"
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        fh.write("{not json\n")
    post(pdir, cid, "good two")
    result = channels.list_messages(PROJECT, cid, projects_dir=pdir)
    assert [m["body"] for m in result["messages"]] == ["good one", "good two"]


def test_post_to_archived_channel_refused(pdir):
    cid = _seed_channel(pdir)
    channels.archive_channel(PROJECT, cid, projects_dir=pdir)
    with pytest.raises(channels.ChannelArchivedError):
        post(pdir, cid, "hello")


# ---------------------------------------------------------------------------
# Mention parsing (spec §4.1)
# ---------------------------------------------------------------------------


def test_parse_mentions_basic_rules():
    assert channels.parse_mentions("hi @rook and @Beta again") == ["rook", "beta"]
    assert channels.parse_mentions("@rook @rook @rook") == ["rook"]
    assert channels.parse_mentions("no mentions here") == []
    assert channels.parse_mentions("") == []
    assert channels.parse_mentions("@a") == []          # 1-char handle: too short
    assert channels.parse_mentions("@ab") == ["ab"]    # 2-char handle: ok
    assert channels.parse_mentions("mail@example.com") == []  # not preceded by boundary
    assert channels.parse_mentions("(@rook) and [@wolfe], {x @sable}") == ["rook", "wolfe", "sable"]
    assert channels.parse_mentions("say @all loudly") == ["all"]  # broadcast parsed, refused later


def test_parse_mentions_strips_code():
    body = "real @rook wake\n```\ncode @ghost here\n```\ninline `@phantom` too"
    assert channels.parse_mentions(body) == ["rook"]
    assert channels.parse_mentions("```\n@nobody\n```") == []


# ---------------------------------------------------------------------------
# Zero-wake-by-default & the guardrail chain (spec §0, §4.1–§4.3)
# ---------------------------------------------------------------------------


def test_post_without_functions_never_wakes(pdir):
    cid = _seed_channel(pdir)
    res = post(pdir, cid, "hello @beta")
    assert res["wake_results"] == [{"handle": "beta", "status": "suppressed_no_wake"}]
    assert not (ch_dir_for(pdir) / "cursors.json").exists()


def test_post_without_mentions_wakes_nobody(pdir):
    cid = _seed_channel(pdir)
    capture = []
    res = post(pdir, cid, "plain note", resolve_mention_fn=BETA_RESOLVER, wake_fn=make_wake_fn(capture))
    assert res["wake_results"] == []
    assert capture == []


def test_broadcast_handles_never_wake(pdir):
    cid = _seed_channel(pdir)
    capture = []
    res = post(
        pdir, cid, "@all @everyone @here @channel @pack @team please look",
        resolve_mention_fn=BETA_RESOLVER, wake_fn=make_wake_fn(capture),
    )
    assert {r["status"] for r in res["wake_results"]} == {"ignored_broadcast"}
    assert len(res["wake_results"]) == 6
    assert capture == []


def test_no_wake_flag_and_non_wakeable_kind(pdir):
    cid = _seed_channel(pdir)
    capture = []
    resolver, wake = BETA_RESOLVER, make_wake_fn(capture)
    flagged = post(pdir, cid, "hi @beta", no_wake=True, resolve_mention_fn=resolver, wake_fn=wake)
    assert flagged["wake_results"] == [{"handle": "beta", "status": "suppressed_no_wake"}]
    system_kind = post(pdir, cid, "hi @beta", kind="system", resolve_mention_fn=resolver, wake_fn=wake)
    assert system_kind["wake_results"] == [{"handle": "beta", "status": "suppressed_no_wake"}]
    assert capture == []
    handoff = post(pdir, cid, "hi @beta", kind="handoff", resolve_mention_fn=resolver, wake_fn=wake)
    assert handoff["wake_results"][0]["status"] == "woken"  # handoff is wakeable
    assert len(capture) == 1


def test_wake_success_advances_cursor_and_records_delta(pdir):
    cid = _seed_channel(pdir)
    post(pdir, cid, "earlier note")     # unread for t-beta but no mentions
    capture = []
    res = post(
        pdir, cid, "ship it @beta",
        resolve_mention_fn=BETA_RESOLVER, wake_fn=make_wake_fn(capture),
    )
    wake = res["wake_results"][0]
    assert wake == {
        "handle": "beta", "target_thread_id": "t-beta", "status": "woken",
        "delta_count": 2, "delta_bytes": wake["delta_bytes"], "hop_count": 1,
    }
    assert wake["delta_bytes"] > 0
    assert capture[0]["target_thread_id"] == "t-beta"
    assert capture[0]["channel_id"] == cid
    assert capture[0]["seq"] == 2
    assert capture[0]["hop_count"] == 1
    assert capture[0]["prompt"].startswith("[Channel Mention | #research-lab | hop: 1/2 | delta: 2/2 msgs (")
    cursors = read_cursors(pdir)
    assert cursors["schema"] == channels.CURSORS_SCHEMA
    entry = cursors["threads"]["t-beta"][cid]
    assert entry["last_read_seq"] == 2
    assert TS_RE.match(entry["last_wake_ts"])


def test_wake_delta_is_scoped_to_targets_unread_window(pdir):
    cid = _seed_channel(pdir)
    post(pdir, cid, "msg one")
    post(pdir, cid, "msg two")
    capture = []
    post(pdir, cid, "ping @beta", resolve_mention_fn=BETA_RESOLVER, wake_fn=make_wake_fn(capture))
    # t-beta has now read through seq 3; the next wake only carries newer messages.
    post(pdir, cid, "msg four")
    capture.clear()
    res = post(pdir, cid, "ping @beta again", resolve_mention_fn=BETA_RESOLVER, wake_fn=make_wake_fn(capture))
    # Cooldown suppresses the immediate second wake for the same target.
    assert res["wake_results"][0]["status"] == "suppressed_cooldown"
    channels.mark_read(PROJECT, cid, thread_id="t-beta", seq=99, projects_dir=pdir)
    capture.clear()
    channels.update_channel(
        PROJECT, cid, {"wake_policy": {"cooldown_sec": 0}}, projects_dir=pdir,
    )
    res2 = post(pdir, cid, "ping @beta thrice", resolve_mention_fn=BETA_RESOLVER, wake_fn=make_wake_fn(capture))
    assert res2["wake_results"][0]["status"] == "woken"
    assert res2["wake_results"][0]["delta_count"] == 1  # only the trigger: cursor read everything


def test_self_mention_suppressed(pdir):
    cid = _seed_channel(pdir)
    resolver = make_resolver({"rook": {"status": "ok", "target_thread_id": "t-rook"}})
    capture = []
    res = post(pdir, cid, "note to self @rook", resolve_mention_fn=resolver, wake_fn=make_wake_fn(capture))
    assert res["wake_results"] == [
        {"handle": "rook", "status": "suppressed_self", "target_thread_id": "t-rook"},
    ]
    assert capture == []


def test_resolver_failure_statuses(pdir):
    cid = _seed_channel(pdir)
    capture = []
    resolver = make_resolver({
        "cross": {"status": "cross_project_refused", "reason": "different project"},
        "paid": {"status": "blocked_paid_route", "retry_after_sec": 60},
    })
    res = post(
        pdir, cid, "hi @unknown @cross @paid",
        resolve_mention_fn=resolver, wake_fn=make_wake_fn(capture),
    )
    by_handle = {r["handle"]: r for r in res["wake_results"]}
    assert by_handle["unknown"]["status"] == "unknown_handle"
    assert by_handle["cross"]["status"] == "cross_project_refused"
    assert by_handle["cross"]["reason"] == "different project"
    assert by_handle["paid"]["status"] == "blocked_paid_route"
    assert by_handle["paid"]["retry_after_sec"] == 60
    assert capture == []


def test_resolver_returning_garbage_is_unknown_handle(pdir):
    cid = _seed_channel(pdir)
    res = post(pdir, cid, "hi @beta", resolve_mention_fn=lambda h, p: "not-a-dict", wake_fn=make_wake_fn())
    assert res["wake_results"] == [{"handle": "beta", "status": "unknown_handle"}]
    res2 = post(pdir, cid, "hi @beta", resolve_mention_fn=lambda h, p: {"status": "ok", "target_thread_id": ""}, wake_fn=make_wake_fn())
    assert res2["wake_results"][0]["status"] == "unknown_handle"  # ok with no target is undeliverable
    assert res2["wake_results"][0]["handle"] == "beta"


def test_system_channel_policy_blocks_agents_allows_humans(pdir):
    channels.ensure_system_channels(PROJECT, projects_dir=pdir)
    capture = []
    res = post(
        PROJECT, "ch_sys_ops_pulse", "ops note @beta",
        resolve_mention_fn=BETA_RESOLVER, wake_fn=make_wake_fn(capture), projects_dir=pdir,
    )
    assert res["wake_results"] == [
        {"handle": "beta", "status": "suppressed_policy", "target_thread_id": "t-beta"},
    ]
    assert capture == []
    res_human = post(
        PROJECT, "ch_sys_ops_pulse", "ops note @beta", author=HUMAN_DION,
        resolve_mention_fn=BETA_RESOLVER, wake_fn=make_wake_fn(capture), projects_dir=pdir,
    )
    assert res_human["wake_results"][0]["status"] == "woken"
    assert len(capture) == 1


def test_pup_fence_and_relaxation(pdir):
    cid = _seed_channel(pdir)
    capture = []
    res = post(
        pdir, cid, "blocker @beta", author=PUP_SABLE,
        resolve_mention_fn=BETA_RESOLVER, wake_fn=make_wake_fn(capture),
    )
    assert res["wake_results"] == [
        {"handle": "beta", "status": "suppressed_pup_fence", "target_thread_id": "t-beta"},
    ]
    assert capture == []
    channels.update_channel(
        PROJECT, cid, {"wake_policy": {"allow_pup_mentions": True}}, projects_dir=pdir,
    )
    res2 = post(
        pdir, cid, "blocker @beta", author=PUP_SABLE,
        resolve_mention_fn=BETA_RESOLVER, wake_fn=make_wake_fn(capture),
    )
    assert res2["wake_results"][0]["status"] == "woken"


def test_fanout_caps(pdir):
    cid = _seed_channel(pdir)
    resolver = make_resolver({f"t{i}": {"status": "ok", "target_thread_id": f"th-i{i}"} for i in range(4)})
    capture = []
    wake = make_wake_fn(capture)
    res = post(
        pdir, cid, "hi @t0 @t1 @t2 @t3",
        resolve_mention_fn=resolver, wake_fn=wake,
    )
    statuses = [r["status"] for r in res["wake_results"]]
    assert statuses == ["woken", "woken", "suppressed_mention_cap", "suppressed_mention_cap"]
    assert len(capture) == 2  # agent cap is 2 wake_fn attempts
    capture.clear()
    res_human = post(
        pdir, cid, "hi @t0 @t1 @t2 @t3", author=HUMAN_DION,
        resolve_mention_fn=resolver, wake_fn=wake,
    )
    statuses_human = [r["status"] for r in res_human["wake_results"]]
    assert statuses_human == ["woken", "woken", "woken", "suppressed_mention_cap"]
    assert len(capture) == 3  # human cap is 3


def test_cooldown_per_target_and_human_bypass(pdir):
    cid = _seed_channel(pdir)
    resolver = make_resolver({
        "beta": {"status": "ok", "target_thread_id": "t-beta"},
        "gamma": {"status": "ok", "target_thread_id": "t-gamma"},
    })
    capture = []
    wake = make_wake_fn(capture)
    first = post(pdir, cid, "hi @beta", resolve_mention_fn=resolver, wake_fn=wake)
    assert first["wake_results"][0]["status"] == "woken"
    second = post(pdir, cid, "again @beta", resolve_mention_fn=resolver, wake_fn=wake)
    assert second["wake_results"][0]["status"] == "suppressed_cooldown"
    retry = second["wake_results"][0]["retry_after_sec"]
    assert 1 <= retry <= channels.DEFAULT_WAKE_POLICY["cooldown_sec"]
    # A different target is unaffected by the cooldown.
    other = post(pdir, cid, "hello @gamma", resolve_mention_fn=resolver, wake_fn=wake)
    assert other["wake_results"][0]["status"] == "woken"
    # Humans bypass the cooldown entirely.
    human = post(pdir, cid, "bump @beta", author=HUMAN_DION, resolve_mention_fn=resolver, wake_fn=wake)
    assert human["wake_results"][0]["status"] == "woken"


def test_hop_limit_and_agent_hop_progression(pdir):
    cid = _seed_channel(pdir)
    capture = []
    wake = make_wake_fn(capture)
    deep = post(pdir, cid, "chain @beta", hop_count=2, resolve_mention_fn=BETA_RESOLVER, wake_fn=wake)
    assert deep["wake_results"] == [
        {"handle": "beta", "status": "suppressed_hop_limit"},
    ]
    assert capture == []
    mid = post(pdir, cid, "chain @beta", hop_count=1, resolve_mention_fn=BETA_RESOLVER, wake_fn=wake)
    assert mid["wake_results"][0]["status"] == "woken"
    assert mid["wake_results"][0]["hop_count"] == 2
    assert capture[-1]["hop_count"] == 2
    # A human author always wakes at hop 1 regardless of hop_count.
    human = post(pdir, cid, "chain @beta", author=HUMAN_DION, hop_count=5, resolve_mention_fn=BETA_RESOLVER, wake_fn=wake)
    assert human["wake_results"][0]["status"] == "woken"
    assert human["wake_results"][0]["hop_count"] == 1


def test_pulse_lock_drain_defers_wakes(pdir):
    cid = _seed_channel(pdir)
    capture = []
    res = post(
        pdir, cid, "hi @beta", is_pulse_lock_drain=True,
        resolve_mention_fn=BETA_RESOLVER, wake_fn=make_wake_fn(capture),
    )
    assert res["wake_results"] == [{"handle": "beta", "status": "deferred_pulse_drain"}]
    assert capture == []
    # The message itself still posts at 0 tokens.
    assert res["message"]["seq"] == 1


def test_wake_fn_failure_keeps_message_and_cursor(pdir):
    cid = _seed_channel(pdir)
    res = post(
        pdir, cid, "hi @beta",
        resolve_mention_fn=BETA_RESOLVER,
        wake_fn=make_wake_fn(ok=False, status="paid_route_rejected", reason="no paid route"),
    )
    assert res["ok"] is True
    assert res["deduped"] is False
    assert res["message"]["seq"] == 1
    entry = res["wake_results"][0]
    assert entry["status"] == "paid_route_rejected"
    assert entry["reason"] == "no paid route"
    assert entry["target_thread_id"] == "t-beta"
    assert entry["hop_count"] == 1
    # A failed wake must not advance the read cursor.
    assert not (ch_dir_for(pdir) / "cursors.json").exists()


def test_wake_fn_non_dict_delivery_is_wake_failed(pdir):
    cid = _seed_channel(pdir)
    res = post(pdir, cid, "hi @beta", resolve_mention_fn=BETA_RESOLVER, wake_fn=lambda **kw: None)
    assert res["wake_results"][0]["status"] == "wake_failed"


def test_author_normalization(pdir):
    cid = _seed_channel(pdir)
    bare = {"handle": "rook2", "role": "human"}
    res = post(pdir, cid, "hello", author=bare)
    author = res["message"]["author"]
    assert author["kind"] == "human"       # inferred from role
    assert author["display_name"] == "rook2"  # falls back to handle
    assert author["emoji"] == ""
    minimal = post(pdir, cid, "hello", author={"handle": "x1"})
    assert minimal["message"]["author"]["kind"] == "agent"


# ---------------------------------------------------------------------------
# Dedup (spec §3)
# ---------------------------------------------------------------------------


def test_dedup_key_hit_and_meta_carried_key(pdir):
    cid = _seed_channel(pdir)
    first = post(pdir, cid, "deploy 42 merged", dedup_key="deploy-42")
    assert first["deduped"] is False
    assert first["message"]["meta"]["dedup_key"] == "deploy-42"
    dupe = post(pdir, cid, "deploy 42 merged", dedup_key="deploy-42")
    assert dupe["deduped"] is True
    assert dupe["message"] == first["message"]
    assert dupe["wake_results"] == []
    assert len(read_jsonl(pdir, cid)) == 1
    assert channels.get_channel(PROJECT, cid, projects_dir=pdir)["last_seq"] == 1
    other = post(pdir, cid, "deploy 43 merged", dedup_key="deploy-43")
    assert other["deduped"] is False
    assert other["message"]["seq"] == 2
    post(pdir, cid, "pulse sweep", meta={"dedup_key": "sweep-1"})
    sweep2 = post(pdir, cid, "pulse sweep", meta={"dedup_key": "sweep-1"})
    assert sweep2["deduped"] is True


def test_dedup_window_expiry(pdir):
    cid = _seed_channel(pdir)
    post(pdir, cid, "old event", dedup_key="old")
    for i in range(channels.DEDUP_WINDOW):
        post(pdir, cid, f"filler {i}")
    again = post(pdir, cid, "old event", dedup_key="old")
    assert again["deduped"] is False
    assert again["message"]["seq"] == channels.DEDUP_WINDOW + 2


# ---------------------------------------------------------------------------
# append_system_event (spec §3)
# ---------------------------------------------------------------------------


def test_append_system_event_autoseeds_and_zero_wake(pdir):
    assert channels.get_channel(PROJECT, "ch_sys_ops_pulse", projects_dir=pdir) is None
    res = channels.append_system_event(
        PROJECT, "ch_sys_ops_pulse", kind="pulse_event",
        body="sweep done @beta", projects_dir=pdir,
    )
    assert res["ok"] is True
    assert res["deduped"] is False
    line = read_jsonl(pdir, "ch_sys_ops_pulse")[-1]
    assert line["author"] == dict(channels.SYSTEM_AUTHOR)
    assert line["kind"] == "pulse_event"
    assert line["body"] == "sweep done @beta"
    # A mention inside a system event never wakes, even though the text parses.
    assert res["wake_results"] == [{"handle": "beta", "status": "suppressed_no_wake"}]
    # Seeding both system channels together; only #ops-pulse carries the event.
    assert channels.get_channel(PROJECT, "ch_sys_deploys", projects_dir=pdir) is not None
    assert read_jsonl(pdir, "ch_sys_deploys") == []


def test_append_system_event_dedup(pdir):
    channels.ensure_system_channels(PROJECT, projects_dir=pdir)
    a = channels.append_system_event(
        PROJECT, "ch_sys_deploys", kind="deploy_event", body="v1 shipped",
        dedup_key="deploy-v1", projects_dir=pdir,
    )
    b = channels.append_system_event(
        PROJECT, "ch_sys_deploys", kind="deploy_event", body="v1 shipped",
        dedup_key="deploy-v1", projects_dir=pdir,
    )
    assert a["deduped"] is False
    assert b["deduped"] is True
    assert len(read_jsonl(pdir, "ch_sys_deploys")) == 1


def test_append_system_event_unknown_channel_not_seeded(pdir):
    with pytest.raises(channels.ChannelNotFoundError):
        channels.append_system_event(
            PROJECT, "ch_custom_x", kind="note", body="hi", projects_dir=pdir,
        )


# ---------------------------------------------------------------------------
# mark_read (spec §4.2.3 cursors)
# ---------------------------------------------------------------------------


def test_mark_read_monotonic_and_per_thread(pdir):
    cid = _seed_channel(pdir)
    assert channels.mark_read(PROJECT, cid, thread_id="t-x", seq=5, projects_dir=pdir)["last_read_seq"] == 5
    assert channels.mark_read(PROJECT, cid, thread_id="t-x", seq=3, projects_dir=pdir)["last_read_seq"] == 5
    assert channels.mark_read(PROJECT, cid, thread_id="t-x", seq=7, projects_dir=pdir)["last_read_seq"] == 7
    cursors = read_cursors(pdir)
    assert cursors["schema"] == channels.CURSORS_SCHEMA
    assert cursors["threads"]["t-x"][cid]["last_read_seq"] == 7
    assert channels.mark_read(PROJECT, cid, thread_id="t-y", seq=2, projects_dir=pdir)["last_read_seq"] == 2


@pytest.mark.parametrize("bad", [-1, "abc", True, 1.5, None])
def test_mark_read_rejects_bad_seq(bad, pdir):
    cid = _seed_channel(pdir)
    with pytest.raises(channels.ChannelError):
        channels.mark_read(PROJECT, cid, thread_id="t-x", seq=bad, projects_dir=pdir)


def test_mark_read_unknown_channel_and_empty_thread(pdir):
    with pytest.raises(channels.ChannelNotFoundError):
        channels.mark_read(PROJECT, "ch_missing_x", thread_id="t-x", seq=1, projects_dir=pdir)
    cid = _seed_channel(pdir)
    with pytest.raises(channels.ChannelError):
        channels.mark_read(PROJECT, cid, thread_id="  ", seq=1, projects_dir=pdir)


def test_mark_read_preserves_last_wake_ts(pdir):
    cid = _seed_channel(pdir)
    post(pdir, cid, "hi @beta", resolve_mention_fn=BETA_RESOLVER, wake_fn=make_wake_fn())
    before = read_cursors(pdir)["threads"]["t-beta"][cid]["last_wake_ts"]
    channels.mark_read(PROJECT, cid, thread_id="t-beta", seq=1, projects_dir=pdir)
    after = read_cursors(pdir)["threads"]["t-beta"][cid]["last_wake_ts"]
    assert after == before
    assert TS_RE.match(after)


# ---------------------------------------------------------------------------
# Crash recovery & concurrency (spec §1.1 atomic-write rules)
# ---------------------------------------------------------------------------


def test_crash_recovery_reconciles_tail_forward(pdir):
    channels.ensure_system_channels(PROJECT, projects_dir=pdir)
    append_raw_line(pdir, "ch_sys_ops_pulse", 7)
    rec = channels.get_channel(PROJECT, "ch_sys_ops_pulse", projects_dir=pdir)
    assert rec["last_seq"] == 7  # reconciled on load
    index = read_index(pdir)
    assert index["channels"]["ch_sys_ops_pulse"]["last_seq"] == 7  # and persisted
    res = post(pdir, "ch_sys_ops_pulse", "after crash", author=dict(channels.SYSTEM_AUTHOR))
    assert res["message"]["seq"] == 8  # never reuses a seq the file already holds


def test_stale_manifest_never_reuses_seq(pdir):
    cid = _seed_channel(pdir)
    for i in range(3):
        post(pdir, cid, f"m{i}")
    path = ch_dir_for(pdir) / "index.json"
    index = json.loads(path.read_text(encoding="utf-8"))
    index["channels"][cid]["last_seq"] = 0  # simulate a manifest lost to a crash
    path.write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    res = post(pdir, cid, "m4")
    assert res["message"]["seq"] == 4
    assert len(read_jsonl(pdir, cid)) == 4


def test_concurrent_posts_get_unique_seqs(pdir):
    cid = _seed_channel(pdir)
    results: list = []
    errors: list = []
    barrier = threading.Barrier(8)

    def worker(i):
        try:
            barrier.wait(timeout=10)
            results.append(post(pdir, cid, f"thread {i}"))
        except Exception as exc:  # noqa: BLE001 - surfaced to the main thread
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert errors == []
    assert len(results) == 8
    seqs = sorted(r["message"]["seq"] for r in results)
    assert seqs == list(range(1, 9))
    assert len(read_jsonl(pdir, cid)) == 8


def test_no_temp_files_left_behind(pdir):
    cid = _seed_channel(pdir)
    post(pdir, cid, "hello", resolve_mention_fn=BETA_RESOLVER, wake_fn=make_wake_fn())
    channels.update_channel(PROJECT, cid, {"title": "T2"}, projects_dir=pdir)
    channels.mark_read(PROJECT, cid, thread_id="t-x", seq=1, projects_dir=pdir)
    channels.archive_channel(PROJECT, cid, projects_dir=pdir)
    names = sorted(f.name for f in ch_dir_for(pdir).iterdir())
    assert names == [f"{cid}.jsonl", "cursors.json", "index.json"]


# ---------------------------------------------------------------------------
# File format hygiene (spec §1.1: UTF-8, LF, no BOM, compact JSONL)
# ---------------------------------------------------------------------------


def test_file_format_lf_utf8_no_bom(pdir):
    cid = _seed_channel(pdir)
    post(pdir, cid, "café — ✓ hello")
    channels.mark_read(PROJECT, cid, thread_id="t-x", seq=1, projects_dir=pdir)
    index_raw = (ch_dir_for(pdir) / "index.json").read_bytes()
    assert not index_raw.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in index_raw
    assert index_raw.endswith(b"\n")
    json.loads(index_raw.decode("utf-8"))
    jsonl_raw = (ch_dir_for(pdir) / f"{cid}.jsonl").read_bytes()
    assert not jsonl_raw.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in jsonl_raw
    assert jsonl_raw.endswith(b"\n")
    # ensure_ascii=False keeps non-ASCII verbatim; separators stay compact.
    assert '"body":"café — ✓ hello"'.encode("utf-8") in jsonl_raw
    lines = [ln for ln in jsonl_raw.decode("utf-8").split("\n") if ln.strip()]
    assert len(lines) == 1
    rec = json.loads(lines[0])
    assert lines[0] == json.dumps(rec, ensure_ascii=False, separators=(",", ":"))


# ---------------------------------------------------------------------------
# Validation & hostile input (spec §1.1)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_pid", ["", "..", "a/b", "a\\b", None, "-lead", "bad id", "x" * 65, "ok.dot/"])
def test_invalid_project_ids_rejected(bad_pid, pdir):
    with pytest.raises(channels.ChannelError):
        channels.list_channels(bad_pid, projects_dir=pdir)


def test_valid_project_ids_accepted(pdir):
    for pid in ("den", "proj-a", "x" * 64):
        channels.ensure_system_channels(pid, projects_dir=pdir)
        assert channels.list_channels(pid, projects_dir=pdir)["channels"]


@pytest.mark.parametrize("bad_cid", ["ch_", "ch_x", "CH_X", "bad_id", "ch_a b", "ch_a/b", "ch_a..b", ""])
def test_invalid_channel_ids_rejected(bad_cid, pdir):
    with pytest.raises(channels.ChannelError):
        channels.post_message(PROJECT, bad_cid, body="hi", author=AGENT_ROOK, projects_dir=pdir)


def test_symlinked_project_dir_refused(pdir, tmp_path):
    real = tmp_path / "elsewhere"
    real.mkdir()
    pdir.mkdir(parents=True, exist_ok=True)
    link = pdir / PROJECT
    try:
        link.symlink_to(real, target_is_directory=True)
    except (OSError, NotImplementedError, AttributeError) as exc:
        pytest.skip(f"symlinks unavailable: {exc}")
    with pytest.raises(channels.ChannelError, match="refusing symlinked"):
        channels.ensure_system_channels(PROJECT, projects_dir=pdir)


def test_index_bom_and_corruption_rejected(pdir):
    channels.ensure_system_channels(PROJECT, projects_dir=pdir)
    path = ch_dir_for(pdir) / "index.json"
    original = path.read_bytes()
    path.write_bytes(b"\xef\xbb\xbf" + original)
    with pytest.raises(channels.ChannelError, match="BOM"):
        channels.ensure_system_channels(PROJECT, projects_dir=pdir)
    path.write_bytes(b"{not json")
    with pytest.raises(channels.ChannelError, match="not valid UTF-8 JSON"):
        channels.ensure_system_channels(PROJECT, projects_dir=pdir)
    path.write_bytes(b'["not-an-object"]')
    with pytest.raises(channels.ChannelError, match="root must be a JSON object"):
        channels.ensure_system_channels(PROJECT, projects_dir=pdir)


def test_tampered_channel_ids_dropped(pdir):
    channels.ensure_system_channels(PROJECT, projects_dir=pdir)
    path = ch_dir_for(pdir) / "index.json"
    index = json.loads(path.read_text(encoding="utf-8"))
    index["channels"]["BAD ID"] = dict(index["channels"]["ch_sys_ops_pulse"])
    index["channels"]["ch_OK_upper"] = {}
    path.write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    assert channels.get_channel(PROJECT, "ch_sys_ops_pulse", projects_dir=pdir) is not None
    # A write forces the cleaned index back to disk.
    channels.append_system_event(
        PROJECT, "ch_sys_ops_pulse", kind="pulse_event", body="sweep", projects_dir=pdir,
    )
    cleaned = read_index(pdir)
    assert set(cleaned["channels"]) == {"ch_sys_ops_pulse", "ch_sys_deploys"}


# ---------------------------------------------------------------------------
# Passive digest (spec §4.4)
# ---------------------------------------------------------------------------


def _rewrite_index(pdir, mutate):
    path = ch_dir_for(pdir) / "index.json"
    index = json.loads(path.read_text(encoding="utf-8"))
    mutate(index)
    path.write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")


def test_digest_format_and_content(pdir):
    channels.ensure_system_channels(PROJECT, projects_dir=pdir)
    channels.append_system_event(PROJECT, "ch_sys_ops_pulse", kind="pulse_event", body="sweep 1", projects_dir=pdir)
    channels.append_system_event(PROJECT, "ch_sys_ops_pulse", kind="pulse_event", body="sweep 2", projects_dir=pdir)
    seed_custom(pdir, slug="alpha")
    post(pdir, "ch_alpha", "alpha note")
    def mutate(ix):
        ix["channels"]["ch_sys_ops_pulse"]["last_message_at"] = "2026-12-22T11:00:00Z"
        ix["channels"]["ch_alpha"]["last_message_at"] = "2026-12-22T12:00:00Z"

    _rewrite_index(pdir, mutate)
    digest = channels.format_unread_channels_digest(PROJECT, "t-x", projects_dir=pdir)
    assert digest.startswith("[Channels: ")
    assert digest.endswith("]")
    assert len(digest) <= channels.DIGEST_MAX_CHARS
    assert "#alpha (1 new)" in digest
    assert "#ops-pulse (2 new)" in digest
    assert digest.index("#alpha") < digest.index("#ops-pulse")  # newest activity first
    assert "GET /api/channels/ch_alpha/messages?since=0" in digest
    # Excluding the triggering channel drops it from the line.
    digest_ex = channels.format_unread_channels_digest(
        PROJECT, "t-x", exclude_channel_ids={"ch_alpha"}, projects_dir=pdir,
    )
    assert "#alpha" not in digest_ex
    assert "GET /api/channels/ch_sys_ops_pulse/messages?since=0" in digest_ex
    # A fully-read channel drops out.
    channels.mark_read(PROJECT, "ch_sys_ops_pulse", thread_id="t-x", seq=2, projects_dir=pdir)
    digest_read = channels.format_unread_channels_digest(PROJECT, "t-x", projects_dir=pdir)
    assert "#ops-pulse" not in digest_read
    # Archived channels never appear.
    channels.archive_channel(PROJECT, "ch_alpha", projects_dir=pdir)
    assert channels.format_unread_channels_digest(PROJECT, "t-x", projects_dir=pdir) == ""


def test_digest_top_three_by_activity(pdir):
    channels.ensure_system_channels(PROJECT, projects_dir=pdir)
    order = ["room-1", "room-2", "room-3", "room-4"]
    for slug in order:
        seed_custom(pdir, slug=slug)
        post(pdir, "ch_" + slug.replace("-", "_"), "note")
    times = {
        "ch_room_1": "2026-12-22T08:00:00Z",
        "ch_room_2": "2026-12-22T09:00:00Z",
        "ch_room_3": "2026-12-22T10:00:00Z",
        "ch_room_4": "2026-12-22T11:00:00Z",
    }

    def mutate(ix):
        for cid, ts in times.items():
            ix["channels"][cid]["last_message_at"] = ts

    _rewrite_index(pdir, mutate)
    digest = channels.format_unread_channels_digest(PROJECT, "t-x", projects_dir=pdir)
    assert "#room-4 (1 new)" in digest
    assert "#room-3 (1 new)" in digest
    assert "#room-2 (1 new)" in digest
    assert "#room-1" not in digest  # top 3 only


def test_digest_char_cap_trims_items(pdir):
    channels.ensure_system_channels(PROJECT, projects_dir=pdir)
    for suffix in ("a", "b", "c"):
        seed_custom(pdir, slug="z" * 59 + "-" + suffix)
        post(pdir, "ch_" + "z" * 59 + "_" + suffix, "note")
    digest = channels.format_unread_channels_digest(PROJECT, "t-x", max_chars=120, projects_dir=pdir)
    assert len(digest) <= 120


def test_digest_empty_cases(pdir):
    # Pure read: a fresh project yields "" and creates no state at all.
    assert channels.format_unread_channels_digest(PROJECT, "t-x", projects_dir=pdir) == ""
    assert not ch_dir_for(pdir).exists()
    # No thread id -> no digest.
    channels.ensure_system_channels(PROJECT, projects_dir=pdir)
    assert channels.format_unread_channels_digest(PROJECT, "", projects_dir=pdir) == ""
    # Nothing unread -> "".
    assert channels.format_unread_channels_digest(PROJECT, "t-x", projects_dir=pdir) == ""
    # One unread message -> the line appears.
    channels.append_system_event(PROJECT, "ch_sys_ops_pulse", kind="pulse_event", body="sweep", projects_dir=pdir)
    digest = channels.format_unread_channels_digest(PROJECT, "t-x", projects_dir=pdir)
    assert digest == "[Channels: #ops-pulse (1 new) — GET /api/channels/ch_sys_ops_pulse/messages?since=0]"


# ---------------------------------------------------------------------------
# Bounded delta envelope (spec §4.3)
# ---------------------------------------------------------------------------

ENV_CHANNEL = {
    "id": "ch_research", "slug": "research", "display_name": "#research",
    "pinned_summary": "", "wake_policy": {"max_hops": 2},
}


def fake_msg(seq, body, name="Rook", ts="2026-12-22T11:00:00Z"):
    return {
        "seq": seq, "body": body, "ts": ts, "kind": "note",
        "author": {"display_name": name, "handle": name.lower()},
    }


def test_envelope_header_and_reply_line():
    env = channels.build_bounded_delta_envelope(
        ENV_CHANNEL, [fake_msg(1, "body one")], hop_count=1,
    )
    lines = env["prompt"].split("\n")
    assert lines[0].endswith("B)]")
    assert re.match(r"^\[Channel Mention \| #research \| hop: 1/2 \| delta: 1/1 msgs \(\d+B\)\]$", lines[0])
    assert lines[1] == "---"
    assert lines[2] == "[#1 11:00Z Rook]: body one"
    assert lines[3] == "---"
    assert lines[4] == "Reply to channel (0 tokens unless you @mention): POST /api/channels/ch_research/messages"
    assert env["delta_count"] == 1
    assert env["total_unread"] == 1
    assert env["truncated_count"] == 0
    assert env["delta_bytes"] == len(lines[2].encode("utf-8"))


def test_envelope_pinned_line_and_hop():
    channel = dict(ENV_CHANNEL, pinned_summary="Focus on tokens", wake_policy={"max_hops": 3})
    env = channels.build_bounded_delta_envelope(channel, [fake_msg(1, "b")], hop_count=2)
    lines = env["prompt"].split("\n")
    assert "hop: 2/3" in lines[0]
    assert lines[1] == "Pinned: Focus on tokens"
    assert env["delta_bytes"] > 0


def test_envelope_caps_at_ten_messages():
    msgs = [fake_msg(i, f"body {i}") for i in range(1, 16)]
    env = channels.build_bounded_delta_envelope(ENV_CHANNEL, msgs, hop_count=1)
    assert env["delta_count"] == 10
    assert env["total_unread"] == 15
    assert env["truncated_count"] == 5
    assert "[#6 " in env["prompt"]   # oldest kept
    assert "[#5 " not in env["prompt"]  # oldest dropped
    assert "[#15 " in env["prompt"]  # trigger always present


def test_envelope_trims_oldest_first_to_byte_cap():
    msgs = [fake_msg(i, "x" * 300) for i in range(1, 9)]
    env = channels.build_bounded_delta_envelope(ENV_CHANNEL, msgs, hop_count=1)
    assert env["delta_bytes"] <= channels.DELTA_MAX_BYTES
    assert 1 <= env["delta_count"] < 8
    assert "[#8 " in env["prompt"]   # the trigger line survives
    assert "[#1 " not in env["prompt"]  # oldest trimmed away


def test_envelope_single_huge_trigger_truncated():
    env = channels.build_bounded_delta_envelope(
        ENV_CHANNEL, [fake_msg(1, "x" * 3000)], hop_count=1,
    )
    assert env["delta_count"] == 1
    assert env["delta_bytes"] <= channels.DELTA_MAX_BYTES
    assert "…" in env["prompt"]
    assert "[#1 " in env["prompt"]
    # The body was truncated toward the 1,600-byte trigger cap, not the full 3,000.
    assert "x" * 1601 not in env["prompt"]


def test_envelope_empty_and_custom_caps():
    env0 = channels.build_bounded_delta_envelope(ENV_CHANNEL, [], hop_count=1)
    assert env0["delta_count"] == 0
    assert env0["delta_bytes"] == 0
    assert "delta: 0/0 msgs (0B)" in env0["prompt"]
    msgs = [fake_msg(i, f"b{i}") for i in range(1, 6)]
    env2 = channels.build_bounded_delta_envelope(ENV_CHANNEL, msgs, hop_count=1, max_messages=2)
    assert env2["delta_count"] == 2
    assert env2["truncated_count"] == 3


# ---------------------------------------------------------------------------
# Plugin events (spec §6.2, events.schema 1.1.0)
# ---------------------------------------------------------------------------


def test_plugin_event_created_payload(pdir):
    rec = seed_custom(pdir, slug="alpha")
    event = channels.build_plugin_channel_event("channels.created", channel=rec)
    assert event["event"] == "channels.created"
    assert event["domain"] == "channels"
    assert TS_RE.match(event["ts"])
    payload = event["payload"]
    assert set(payload) == {"project_id", "channel_id", "slug", "kind", "initiative_id", "ts"}
    assert payload["project_id"] == PROJECT
    assert payload["channel_id"] == "ch_alpha"
    assert payload["slug"] == "alpha"
    assert payload["kind"] == "custom"
    assert payload["initiative_id"] is None


def test_plugin_event_message_posted_payload(pdir):
    cid = _seed_channel(pdir)
    res = post(pdir, cid, "hello @beta\n  world", resolve_mention_fn=BETA_RESOLVER, wake_fn=make_wake_fn())
    event = channels.build_plugin_channel_event(
        "channels.message_posted", channel=res["channel"], message=res["message"],
    )
    payload = event["payload"]
    assert payload["seq"] == 1
    assert payload["kind"] == "note"
    assert payload["author_handle"] == "rook"
    assert payload["author_kind"] == "agent"
    assert payload["body_excerpt"] == "hello @beta world"
    assert payload["mentions"] == ["beta"]
    assert payload["wake_count"] == 1
    assert "t-rook" not in json.dumps(payload)  # zero thread-id leakage
    assert len(payload["body_excerpt"]) <= 200


def test_plugin_event_excerpt_capped(pdir):
    cid = _seed_channel(pdir)
    res = post(pdir, cid, "word " * 200)
    event = channels.build_plugin_channel_event(
        "channels.message_posted", channel=res["channel"], message=res["message"],
    )
    excerpt = event["payload"]["body_excerpt"]
    assert len(excerpt) <= 200
    assert excerpt == ("word " * 200).strip()[:200]


def test_plugin_event_archived_payload(pdir):
    cid = _seed_channel(pdir)
    rec = channels.archive_channel(PROJECT, cid, projects_dir=pdir)
    payload = channels.build_plugin_channel_event("channels.archived", channel=rec)["payload"]
    assert set(payload) == {"project_id", "channel_id", "slug", "archived", "ts"}
    assert payload["archived"] is True
    rec2 = channels.archive_channel(PROJECT, cid, archived=False, projects_dir=pdir)
    assert channels.build_plugin_channel_event("channels.archived", channel=rec2)["payload"]["archived"] is False


def test_plugin_event_wake_triggered_payload(pdir):
    cid = _seed_channel(pdir)
    res = post(pdir, cid, "hi @beta", resolve_mention_fn=BETA_RESOLVER, wake_fn=make_wake_fn())
    wake_result = res["wake_results"][0]
    payload = channels.build_plugin_channel_event(
        "channels.wake_triggered", channel=res["channel"], wake_result=wake_result,
    )["payload"]
    assert set(payload) == {
        "project_id", "channel_id", "target_handle", "status",
        "delta_count", "delta_bytes", "hop_count", "ts",
    }
    assert payload["target_handle"] == "beta"
    assert payload["status"] == "woken"
    assert payload["delta_count"] == wake_result["delta_count"]
    assert payload["delta_bytes"] == wake_result["delta_bytes"]
    assert payload["hop_count"] == 1
    assert payload["channel_id"] == cid


def test_plugin_event_invalid_inputs(pdir):
    rec = seed_custom(pdir)
    with pytest.raises(channels.ChannelError):
        channels.build_plugin_channel_event("channels.bogus", channel=rec)
    with pytest.raises(channels.ChannelError):
        channels.build_plugin_channel_event("channels.message_posted", channel=rec)
    with pytest.raises(channels.ChannelError):
        channels.build_plugin_channel_event("channels.wake_triggered", channel=rec)
    with pytest.raises(channels.ChannelError):
        channels.build_plugin_channel_event("channels.created", channel="not-a-dict")


# ---------------------------------------------------------------------------
# core-contracts.json (reserved route + events schema bump)
# ---------------------------------------------------------------------------


def test_core_contracts_channels_route_and_events_schema():
    reg = pc.load_core_contracts()
    prefixes = reg["reservedRoutePrefixes"]
    assert "/api/channels" in prefixes
    for legacy in ("/api/beads", "/api/permissions", "/api/updates", "/api/pulse"):
        assert legacy in prefixes
    assert reg["contracts"]["events.schema"] == "1.1.0"
    raw = (WOLFEDEN_DIR / "core-contracts.json").read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r" not in raw
    json.loads(raw.decode("utf-8"))


# ---------------------------------------------------------------------------
# Sandbox hermeticity
# ---------------------------------------------------------------------------


def test_all_state_lives_under_tmp_path(pdir, tmp_path):
    cid = _seed_channel(pdir)
    post(pdir, cid, "hello", resolve_mention_fn=BETA_RESOLVER, wake_fn=make_wake_fn())
    channels.mark_read(PROJECT, cid, thread_id="t-x", seq=1, projects_dir=pdir)
    assert ch_dir_for(pdir).is_dir()
    assert not is_under_live_home_state(ch_dir_for(pdir))
    assert not is_under_live_home_state(pdir)
    for path in ch_dir_for(pdir).iterdir():
        assert path.is_relative_to(tmp_path)