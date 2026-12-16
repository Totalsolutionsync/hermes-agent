"""Kynver bug #d3c91699: names Will gave Forge must survive.

Will told Forge "the owners are Nicole Curcio and Nick Di Biase" without being asked. The plugin only posted
turns that answered a question, so the names never reached Contacts; then compaction summarised them away
and Forge asked again. (a) the plugin now posts a turn that names a person with a role, so the server upserts
the contact; (b) the compaction anchor keeps named people and the contact details the user typed.
"""

from __future__ import annotations

from agent.context_compressor import _build_anchor_index
from agent.named_people import contact_details, named_people

WILL_SAID = "The owners of 3410 SE 56th Ave are Nicole Curcio and Nick Di Biase. Nicole's cell is 503-555-0142."


def test_named_people_reads_both_owners_from_wills_message():
    assert named_people(WILL_SAID) == ["Nicole Curcio (owner)", "Nick Di Biase (owner)"]
    assert contact_details(WILL_SAID) == ["503-555-0142", "3410 SE 56th Ave"]


def test_named_people_ignores_companies_capitalised_phrases_and_first_names_alone():
    for text in (
        "the owner of Smith Construction LLC called",
        "The Owner Is Here",
        "Will is the owner",
        "Nicole is the owner",
        "email the client about the invoice",
    ):
        assert named_people(text) == [], text


def test_compaction_anchor_keeps_named_people_and_their_details():
    turns = [{"role": "user", "content": WILL_SAID}]
    # Bury the names under a long tool-heavy stretch, as in the incident session.
    turns += [{"role": "assistant", "content": f"Editing contracts/str-3410-v{i}.md now."} for i in range(2, 9)]
    anchor = _build_anchor_index(turns)
    assert "people: Nicole Curcio (owner), Nick Di Biase (owner)" in anchor
    assert "503-555-0142" in anchor
    # People come first so the anchor budget cannot drop them behind file names.
    assert anchor.index("people:") < anchor.index("files:")


def test_compaction_anchor_takes_people_from_user_text_only():
    anchor = _build_anchor_index(
        [
            {"role": "user", "content": "draft the agreement"},
            {"role": "assistant", "content": "The owners are Jane Placeholder and John Example?"},
        ]
    )
    assert "people:" not in anchor


def test_sync_turn_posts_an_unprompted_message_that_names_people(tmp_path, monkeypatch):
    from plugins.memory.kynver import KynverMemoryProvider
    from tests.plugins.memory.test_kynver_provider import FakeClient

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    client = FakeClient()
    client.config.session_sync_disabled = True
    provider = KynverMemoryProvider(client=client)
    provider.initialize("session-1", platform="telegram")
    provider.sync_turn(
        WILL_SAID,
        "Got it, drafting now.",
        session_id="session-1",
        messages=[
            {"role": "assistant", "content": "Done with the listing copy."},
            {"role": "user", "content": WILL_SAID},
            {"role": "assistant", "content": "Got it, drafting now."},
        ],
    )
    provider._wait_user_answer_captures(1.0)

    posts = [c for c in client.calls if c[1] == "/memory/user-answers"]
    assert len(posts) == 1
    assert posts[0][2]["userMessage"] == WILL_SAID
    assert posts[0][2]["author"]["type"] == "user"


def test_sync_turn_still_posts_nothing_for_ordinary_chat(tmp_path, monkeypatch):
    from plugins.memory.kynver import KynverMemoryProvider
    from tests.plugins.memory.test_kynver_provider import FakeClient

    monkeypatch.setenv("HERMES_HOME", str(tmp_path))
    client = FakeClient()
    client.config.session_sync_disabled = True
    provider = KynverMemoryProvider(client=client)
    provider.initialize("session-1", platform="telegram")
    provider.sync_turn(
        "Looks good, ship it",
        "Shipping.",
        messages=[
            {"role": "assistant", "content": "Draft is ready."},
            {"role": "user", "content": "Looks good, ship it"},
            {"role": "assistant", "content": "Shipping."},
        ],
    )
    provider._wait_user_answer_captures(1.0)
    assert [c for c in client.calls if c[1] == "/memory/user-answers"] == []
