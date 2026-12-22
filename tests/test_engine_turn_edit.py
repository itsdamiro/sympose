"""`run_turn`'s edit tool (docs/decisions/072): a persona told the note open in the editor can propose changes to it,
as tool calls on a model that can call tools and as a marked block on one that cannot, in every mode but `plan`, and
only when the caller (the web app) asks for it. The model is a fake; the persona and settings are temporary."""

import pytest
from helpers import write_persona

from sympose import note_changes, settings_store
from sympose.engine import edit_mode, edit_tools, sharing, tool_support, turn
from sympose.engine.edit_turn import OpenNote
from sympose.engine.model import ModelReply
from sympose.engine.model_tools import ToolCall
from sympose import note_changes_store as store

LOCAL = "ollama_chat/gemma2:9b"
CLOUD = "gemini/gemini-flash-latest"
NOTE = OpenNote("Garden plan.md", "I run three times a week.\n\n- Pack charger\n")
MARKER = '<!-- propose_edit: {"find": "three times", "replace": "four times", "say": "Changed the count."} -->'


@pytest.fixture(autouse=True)
def scratch(tmp_path, monkeypatch):
    base = tmp_path / "profiles"
    write_persona(base, "samantha", "name: Samantha\nvault_folders: []\nsympose_reference: false\n")
    monkeypatch.setenv("SYMPOSE_PROFILES_DIR", str(base))
    monkeypatch.delenv("VAULT_PATHS", raising=False)
    monkeypatch.setenv("SYMPOSE_SETTINGS_PATH", str(tmp_path / "settings.json"))
    monkeypatch.setattr(turn.budget, "_native_max", lambda model: None)
    monkeypatch.setattr(tool_support.litellm, "supports_function_calling", lambda model: model == CLOUD)


def model_that(monkeypatch, *replies):
    seen, queue = [], list(replies)

    def call_model(messages, model=None, **kwargs):
        seen.append({"messages": [dict(m) for m in messages], "model": model, **kwargs})
        return queue.pop(0)

    monkeypatch.setattr(turn.model_mod, "call_model", call_model)
    return seen


def waiting() -> list[dict]:
    entry = store.read("samantha", NOTE.path)
    return entry["proposals"] if entry else []


def test_a_turn_that_does_not_ask_for_edits_gets_none_of_it(monkeypatch):
    seen = model_that(monkeypatch, ModelReply("Hi", 5))

    turn.run_turn("samantha", "hello", model=LOCAL)

    assert "propose_edit" not in seen[0]["messages"][-1]["content"] and "tools" not in seen[0]


def test_the_open_note_and_the_rules_come_with_the_message_but_the_conversation_keeps_only_the_message(monkeypatch):
    seen = model_that(monkeypatch, ModelReply("Hi", 5))

    result = turn.run_turn("samantha", "make it four", model=LOCAL, open_note=NOTE)

    sent = seen[0]["messages"][-1]["content"]
    assert "three times a week" in sent and "make it four" in sent and "<!-- propose_edit:" in sent
    from sympose.engine import session
    saved = session.load_session("samantha", result.session_id)
    assert session.history_as_messages(saved)[0]["content"] == "make it four"


def test_a_marker_from_a_model_that_cannot_call_tools_becomes_a_proposal_and_leaves_the_reply(monkeypatch):
    model_that(monkeypatch, ModelReply(f"I will change the count.\n{MARKER}", 5))

    result = turn.run_turn("samantha", "make it four", model=LOCAL, open_note=NOTE)

    assert result.reply == "I will change the count."
    (p,) = waiting()
    assert (p["find"], p["replace"]) == ("three times", "four times")
    assert result.lookups == [{"tool": "propose_edit", "saved": True}]


def test_a_model_that_can_call_tools_is_given_the_pair_and_the_call_makes_a_proposal(monkeypatch):
    sharing.set_approved(sharing.OPEN_NOTE, True)
    call = ToolCall("c1", "propose_edit", '{"find": "three times", "replace": "four times", "say": "s"}')
    seen = model_that(monkeypatch, ModelReply("", None, tool_calls=(call,)), ModelReply("Proposed it.", 5))

    result = turn.run_turn("samantha", "make it four", model=CLOUD, open_note=NOTE)

    assert seen[0]["tools"] == edit_tools.TOOLS
    assert result.reply == "Proposed it." and len(waiting()) == 1
    assert "<!--" not in seen[0]["messages"][-1]["content"]


def test_plan_gives_no_tool_and_no_note_and_a_marker_she_writes_anyway_is_left_alone(monkeypatch):
    settings_store.set(edit_mode.SETTING, "plan")
    seen = model_that(monkeypatch, ModelReply(f"Sure.\n{MARKER}", 5))

    result = turn.run_turn("samantha", "make it four", model=CLOUD, open_note=NOTE)

    assert "tools" not in seen[0] and "three times a week" not in seen[0]["messages"][-1]["content"]
    assert waiting() == []
    assert "propose_edit" in result.reply  # not ours to strip when nothing was offered; shown as written


def test_a_passage_found_twice_is_told_to_the_user_not_filed(monkeypatch):
    twice = OpenNote("Garden plan.md", "- Pack charger\n- Pack charger\n")
    bad = '<!-- propose_edit: {"find": "- Pack charger", "replace": "x", "say": "s"} -->'
    model_that(monkeypatch, ModelReply(f"Done.\n{bad}", 5))

    result = turn.run_turn("samantha", "rename it", model=LOCAL, open_note=twice)

    assert "could not be placed" in result.reply and waiting() == []


def test_edits_on_with_no_note_open_offers_a_new_note_only(monkeypatch):
    seen = model_that(monkeypatch, ModelReply("Here.\n" + '<!-- propose_note: {"text": "# Seeds", "title": "Seeds", "say": "s"} -->', 5))

    turn.run_turn("samantha", "write a seed note", model=LOCAL, edits=True)

    assert "propose_note" in seen[0]["messages"][-1]["content"] and "propose_edit" not in seen[0]["messages"][-1]["content"]
    assert note_changes.drafts("samantha")[0]["name"] == "Seeds"


def test_a_note_a_real_turn_proposes_for_a_source_is_tagged_and_the_one_past_its_limit_is_refused(monkeypatch):
    from sympose import draft_limit

    settings_store.set(draft_limit.SETTING, 1)
    first = '<!-- propose_note: {"text": "# Seeds", "title": "Seeds", "say": "s"} -->'
    second = '<!-- propose_note: {"text": "# Beds", "title": "Beds", "say": "s"} -->'
    model_that(monkeypatch, ModelReply("Here.\n" + first, 5), ModelReply("Again.\n" + second, 5))

    filing = draft_limit.Filing(draft_limit.SLACK)
    turn.run_turn("samantha", "write a seed note", model=LOCAL, edits=True, filing=filing)
    refused = turn.run_turn("samantha", "and a beds note", model=LOCAL, edits=True, filing=filing)

    assert draft_limit.waiting("samantha", draft_limit.SLACK) == 1 and [d["name"] for d in note_changes.drafts("samantha")] == ["Seeds"]
    assert "1 draft from Slack is waiting" in refused.reply


def test_a_note_a_tool_call_proposes_in_a_turn_is_tagged_and_listed_by_the_turns_filing(monkeypatch):
    from sympose import draft_limit

    sharing.set_approved(sharing.OPEN_NOTE, True)
    call = ToolCall("c1", "propose_note", '{"text": "# Seeds", "title": "Seeds", "say": "s"}')
    model_that(monkeypatch, ModelReply("", None, tool_calls=(call,)), ModelReply("Proposed it.", 5))
    filing = draft_limit.Filing(draft_limit.SLACK)

    turn.run_turn("samantha", "write a seed note", model=CLOUD, edits=True, filing=filing)

    ((path, proposal_id),) = filing.made
    assert note_changes.pending_new_note("samantha", path, proposal_id)["source"] == draft_limit.SLACK and len(note_changes.drafts("samantha")) == 1


def test_when_the_tools_are_refused_the_turn_is_retried_with_the_marker(monkeypatch):
    sharing.set_approved(sharing.OPEN_NOTE, True)
    from sympose.engine import lookup
    calls = {"n": 0}

    def call_model(messages, model=None, **kwargs):
        calls["n"] += 1
        if "tools" in kwargs and kwargs["tools"]:
            raise lookup.ToolsRefused("no")
        return ModelReply(f"ok\n{MARKER}", 5)

    monkeypatch.setattr(turn.model_mod, "call_model", call_model)
    monkeypatch.setattr(lookup.model_mod, "call_model", call_model, raising=False)

    result = turn.run_turn("samantha", "make it four", model=CLOUD, open_note=NOTE)

    assert len(waiting()) == 1 and result.reply == "ok"


def test_the_retry_with_the_marker_files_for_the_same_source(monkeypatch):
    from sympose import draft_limit
    from sympose.engine import lookup

    sharing.set_approved(sharing.OPEN_NOTE, True)
    note = '<!-- propose_note: {"text": "# Seeds", "title": "Seeds", "say": "s"} -->'

    def call_model(messages, model=None, **kwargs):
        if kwargs.get("tools"):
            raise lookup.ToolsRefused("no")
        return ModelReply(f"ok\n{note}", 5)

    monkeypatch.setattr(turn.model_mod, "call_model", call_model)
    monkeypatch.setattr(lookup.model_mod, "call_model", call_model, raising=False)
    filing = draft_limit.Filing(draft_limit.SLACK)

    turn.run_turn("samantha", "write a seed note", model=CLOUD, edits=True, filing=filing)

    ((path, proposal_id),) = filing.made
    assert note_changes.pending_new_note("samantha", path, proposal_id)["source"] == draft_limit.SLACK and len(note_changes.drafts("samantha")) == 1


def test_a_cloud_model_is_not_sent_the_open_note_until_the_user_approves_it(monkeypatch):
    seen = model_that(monkeypatch, ModelReply("I cannot see it.", 5))

    result = turn.run_turn("samantha", "make it four", model=CLOUD, open_note=NOTE)

    assert "three times" not in seen[0]["messages"][-1]["content"] and not waiting()
    assert result.sent["withheld"] == [sharing.OPEN_NOTE] and sharing.OPEN_NOTE not in result.sent["cloud"]


def test_an_approved_cloud_model_is_sent_the_open_note_and_the_turn_says_so(monkeypatch):
    sharing.set_approved(sharing.OPEN_NOTE, True)
    seen = model_that(monkeypatch, ModelReply("ok", 5), ModelReply("ok", 5))

    result = turn.run_turn("samantha", "make it four", model=CLOUD, open_note=NOTE)

    assert "three times" in seen[0]["messages"][-1]["content"]
    assert sharing.OPEN_NOTE in result.sent["cloud"] and result.sent["withheld"] == []


def test_a_comment_marker_in_a_turn_becomes_her_comment_on_the_open_note(monkeypatch):
    marker = '<!-- comment_on: {"find": "three times", "text": "Is that every week?"} -->'
    model_that(monkeypatch, ModelReply(f"One question.\n{marker}", 5))

    result = turn.run_turn("samantha", "what do you think?", model=LOCAL, open_note=NOTE)

    entry = store.read("samantha", NOTE.path)
    assert result.reply == "One question." and entry["annotations"][0]["author"] == "persona"
    assert result.lookups == [{"tool": "comment_on", "saved": True}]


def test_with_no_note_open_she_is_given_only_the_tools_that_need_no_note(monkeypatch):
    seen = model_that(monkeypatch, ModelReply("ok", 5))
    sharing.set_approved(sharing.OPEN_NOTE, True)

    turn.run_turn("samantha", "hi", model=CLOUD, edits=True)

    assert [t["function"]["name"] for t in seen[0]["tools"]] == ["propose_note", "show_note", "propose_folder_definition"]


def test_the_users_open_comments_come_with_the_message_for_a_local_model(monkeypatch):
    note_changes.annotate("samantha", NOTE.path, NOTE.text, quote="three times", text="Is that every week?", author="user")
    seen = model_that(monkeypatch, ModelReply("ok", 5))

    turn.run_turn("samantha", "any thoughts?", model=LOCAL, open_note=NOTE)

    assert "Is that every week?" in seen[0]["messages"][-1]["content"]


LONG = OpenNote("Garden plan.md", "# Garden\n\nIntro words.\n\n## Beds\n\nTomatoes by the fence.\nCarrots in the long bed.\n\n## Schedule\n\nWater every morning.\n")
POINTED = turn.edit_turn.Attached("Carrots in the long bed.")


def test_a_model_with_tools_gets_the_section_of_an_attached_passage_not_the_whole_note(monkeypatch):
    sharing.set_approved(sharing.OPEN_NOTE, True)
    seen = model_that(monkeypatch, ModelReply("ok", 5))

    turn.run_turn("samantha", "make this bold", model=CLOUD, open_note=LONG, attached=[POINTED])

    sent = seen[0]["messages"][-1]["content"]
    assert "Carrots in the long bed." in sent and "Tomatoes by the fence." in sent  # the section it is in
    assert "Water every morning." not in sent and "Intro words." not in sent  # not the rest
    assert "## Schedule" in sent  # but the headings are


def test_the_turn_record_counts_the_passages_attached_and_keeps_none_of_their_words(monkeypatch):
    model_that(monkeypatch, ModelReply("ok", 5), ModelReply("ok", 5))

    attached = turn.run_turn("samantha", "make this bold", model=LOCAL, open_note=LONG, attached=[POINTED, turn.edit_turn.Attached("Water every morning.")])
    plain = turn.run_turn("samantha", "hi", model=LOCAL, open_note=LONG)

    assert attached.sent["attached"] == 2 and "attached" not in plain.sent
    assert "Carrots" not in str(attached.sent)


def test_a_model_without_tools_gets_the_whole_note_whatever_is_attached(monkeypatch):
    seen = model_that(monkeypatch, ModelReply("ok", 5))

    turn.run_turn("samantha", "make this bold", model=LOCAL, open_note=LONG, attached=[POINTED])

    assert "Water every morning." in seen[0]["messages"][-1]["content"]


def test_nothing_attached_or_an_attachment_not_in_the_note_sends_the_whole_note(monkeypatch):
    sharing.set_approved(sharing.OPEN_NOTE, True)
    seen = model_that(monkeypatch, ModelReply("ok", 5), ModelReply("ok", 5))

    turn.run_turn("samantha", "tidy", model=CLOUD, open_note=LONG)
    turn.run_turn("samantha", "tidy", model=CLOUD, open_note=LONG, attached=[turn.edit_turn.Attached("words that are not there")])

    assert all("Water every morning." in s["messages"][-1]["content"] for s in seen)


def test_an_attachment_does_not_change_which_note_her_changes_are_checked_against(monkeypatch):
    marker = '<!-- propose_edit: {"find": "Water every morning.", "replace": "Water at dawn.", "say": "Changed."} -->'
    model_that(monkeypatch, ModelReply(f"ok\n{marker}", 5))

    result = turn.run_turn("samantha", "change the schedule", model=LOCAL, open_note=LONG, attached=[POINTED])

    assert result.lookups == [{"tool": "propose_edit", "saved": True}]


def test_a_cloud_model_is_not_sent_the_comments_until_approved_and_the_turn_says_so(monkeypatch):
    note_changes.annotate("samantha", NOTE.path, NOTE.text, quote="three times", text="Is that every week?", author="user")
    sharing.set_approved(sharing.OPEN_NOTE, True)
    seen = model_that(monkeypatch, ModelReply("ok", 5))

    result = turn.run_turn("samantha", "any thoughts?", model=CLOUD, open_note=NOTE)

    sent = seen[0]["messages"][-1]["content"]
    assert "Is that every week?" not in sent and "three times a week" in sent
    assert result.sent["withheld"] == [sharing.ANNOTATIONS]


def test_an_approved_cloud_model_gets_the_comments_and_the_record_names_the_category(monkeypatch):
    note_changes.annotate("samantha", NOTE.path, NOTE.text, quote="three times", text="Is that every week?", author="user")
    sharing.set_approved(sharing.OPEN_NOTE, True)
    sharing.set_approved(sharing.ANNOTATIONS, True)
    seen = model_that(monkeypatch, ModelReply("ok", 5))

    result = turn.run_turn("samantha", "any thoughts?", model=CLOUD, open_note=NOTE)

    assert "Is that every week?" in seen[0]["messages"][-1]["content"]
    assert sharing.ANNOTATIONS in result.sent["cloud"] and result.sent["withheld"] == []


def test_the_second_message_of_a_conversation_says_which_comments_are_new_since_the_first(monkeypatch):
    seen = model_that(monkeypatch, ModelReply("One", 5), ModelReply("Two", 5))
    note_changes.annotate("samantha", NOTE.path, NOTE.text, quote="three times", text="Old doubt", author="user")

    first = turn.run_turn("samantha", "hello", model=LOCAL, open_note=NOTE, edits=True)
    monkeypatch.setattr(note_changes, "_now", lambda: "2999-01-01T00:00:00+00:00")  # after anything the first turn recorded
    note_changes.annotate("samantha", NOTE.path, NOTE.text, quote="Pack charger", text="New doubt", author="user")
    turn.run_turn("samantha", "and now?", model=LOCAL, open_note=NOTE, edits=True, session_id=first.session_id)

    assert "since your last reply" not in seen[0]["messages"][-1]["content"]  # nothing to compare with yet
    second = seen[1]["messages"][-1]["content"]
    assert "On “Pack charger” (new since your last reply):" in second
    assert "On “three times” (from before your last reply):" in second


def test_the_label_is_relative_to_the_latest_message_not_the_first(monkeypatch):
    from datetime import datetime, timezone

    from sympose.engine import session

    clock = iter(f"2026-10-05T{hour}:00:00+00:00" for hour in ("10", "12", "14"))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(next(clock)).astimezone(tz or timezone.utc)

    monkeypatch.setattr(session, "datetime", Clock)
    seen = model_that(monkeypatch, ModelReply("One", 5), ModelReply("Two", 5), ModelReply("Three", 5))
    first = turn.run_turn("samantha", "hello", model=LOCAL, open_note=NOTE, edits=True)  # recorded at 10:00
    monkeypatch.setattr(note_changes, "_now", lambda: "2026-10-05T11:00:00+00:00")  # between messages one and two
    note_changes.annotate("samantha", NOTE.path, NOTE.text, quote="three times", text="Asked between one and two", author="user")
    turn.run_turn("samantha", "second", model=LOCAL, open_note=NOTE, edits=True, session_id=first.session_id)  # 12:00
    turn.run_turn("samantha", "third", model=LOCAL, open_note=NOTE, edits=True, session_id=first.session_id)  # 14:00

    assert "(new since your last reply)" in seen[1]["messages"][-1]["content"]  # added after message one
    assert "(from before your last reply)" in seen[2]["messages"][-1]["content"]  # but not new at message three


def test_a_decision_on_her_comment_is_told_to_her_in_the_next_message_once(monkeypatch):
    from datetime import datetime, timezone

    from sympose.engine import session

    clock = iter(f"2026-10-05T{hour}:00:00+00:00" for hour in ("10", "12", "14"))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.fromisoformat(next(clock)).astimezone(tz or timezone.utc)

    monkeypatch.setattr(session, "datetime", Clock)
    seen = model_that(monkeypatch, ModelReply("One", 5), ModelReply("Two", 5), ModelReply("Three", 5))
    note_changes.annotate("samantha", NOTE.path, NOTE.text, quote="three times", text="Is that right?", author="persona")
    root = store.read("samantha", NOTE.path)["annotations"][0]
    first = turn.run_turn("samantha", "hello", model=LOCAL, open_note=NOTE, edits=True)  # recorded at 10:00
    note_changes.reply("samantha", NOTE.path, root["id"], text="No, it is four.", author="user")
    monkeypatch.setattr(note_changes, "_now", lambda: "2026-10-05T11:00:00+00:00")  # between messages one and two
    note_changes.change_annotation("samantha", NOTE.path, root["id"], verdict=note_changes.DECLINED)
    turn.run_turn("samantha", "second", model=LOCAL, open_note=NOTE, edits=True, session_id=first.session_id)  # 12:00
    turn.run_turn("samantha", "third", model=LOCAL, open_note=NOTE, edits=True, session_id=first.session_id)  # 14:00

    assert "the user decided on your comments" not in seen[0]["messages"][-1]["content"]  # nothing to tell on the first message
    second = seen[1]["messages"][-1]["content"]
    assert "the user decided on your comments" in second
    assert "On “three times”: declined, the user wrote: No, it is four." in second
    assert "the user decided on your comments" not in seen[2]["messages"][-1]["content"]  # told once


TWICE = OpenNote("Garden plan.md", "# Garden\n\n## Beds\n\nWater every morning.\n\n## Schedule\n\nWater every morning.\n")
SCHEDULE = turn.edit_turn.Attached("Water every morning.", before="## Schedule\n\n", after="\n")
WATER = '{"find": "Water every morning.", "replace": "Water at dawn.", "say": "Changed."}'


def test_a_passage_found_twice_in_the_note_is_placed_in_the_section_she_was_shown(monkeypatch):
    sharing.set_approved(sharing.OPEN_NOTE, True)
    call = ToolCall("c1", "propose_edit", WATER)
    model_that(monkeypatch, ModelReply("", None, tool_calls=(call,)), ModelReply("Done.", 5))

    result = turn.run_turn("samantha", "change this", model=CLOUD, open_note=TWICE, attached=[SCHEDULE])

    assert result.lookups == [{"tool": "propose_edit", "saved": True}]
    (p,) = waiting()
    assert p["find"] == "Water every morning." and p["before"].endswith("## Schedule\n\n")
    assert note_changes.status(p, TWICE.text) == note_changes.PENDING  # and the user's editor finds it in the Schedule section


def test_the_same_request_without_an_attachment_is_still_refused(monkeypatch):
    sharing.set_approved(sharing.OPEN_NOTE, True)
    call = ToolCall("c1", "propose_edit", WATER)
    model_that(monkeypatch, ModelReply("", None, tool_calls=(call,)), ModelReply("It is in twice.", 5))

    result = turn.run_turn("samantha", "change it", model=CLOUD, open_note=TWICE)

    assert result.lookups == [{"tool": "propose_edit", "saved": False}] and waiting() == []


# What the user decided on her comments is told to her once and then removed (docs/decisions/069, amended 2026-10-07).
FUTURE = "2099-01-01T00:00:00+00:00"


def decided_after_a_first_turn(monkeypatch, model, verdict=note_changes.ACCEPTED):
    """A conversation with one reply in it, then the user's verdict on a comment of hers; returns the session and the comment."""
    first = turn.run_turn("samantha", "hi", model=model, open_note=NOTE)
    root = note_changes.annotate("samantha", NOTE.path, NOTE.text, quote="three times", text="Is that every week?", author="persona")
    with monkeypatch.context() as later:
        later.setattr(note_changes, "_now", lambda: FUTURE)
        note_changes.change_annotation("samantha", NOTE.path, root["id"], verdict=verdict)
    return first.session_id, root


def hers_left() -> list[dict]:
    return [a for a in (store.read("samantha", NOTE.path) or {"annotations": []})["annotations"] if a.get("author") == "persona"]


def test_a_decision_is_told_in_the_next_message_and_the_comment_is_gone_after_it(monkeypatch):
    seen = model_that(monkeypatch, ModelReply("hello", 5), ModelReply("ok", 5), ModelReply("ok", 5))
    sid, _ = decided_after_a_first_turn(monkeypatch, LOCAL, note_changes.DECLINED)

    turn.run_turn("samantha", "next", model=LOCAL, session_id=sid, open_note=NOTE)
    turn.run_turn("samantha", "and again", model=LOCAL, session_id=sid, open_note=NOTE)

    assert "decided on your comments" in seen[1]["messages"][-1]["content"]
    assert "decided on your comments" not in seen[2]["messages"][-1]["content"]
    assert hers_left() == []


def test_a_decision_made_while_the_reply_is_being_written_is_not_removed(monkeypatch):
    seen = model_that(monkeypatch, ModelReply("hello", 5), ModelReply("ok", 5))
    first = turn.run_turn("samantha", "hi", model=LOCAL, open_note=NOTE)
    root = note_changes.annotate("samantha", NOTE.path, NOTE.text, quote="three times", text="Is that every week?", author="persona")
    real_call = turn.model_mod.call_model

    def decide_during(messages, **kwargs):
        with monkeypatch.context() as later:
            later.setattr(note_changes, "_now", lambda: FUTURE)
            note_changes.change_annotation("samantha", NOTE.path, root["id"], verdict=note_changes.ACCEPTED)
        return real_call(messages, **kwargs)

    monkeypatch.setattr(turn.model_mod, "call_model", decide_during)
    turn.run_turn("samantha", "next", model=LOCAL, session_id=first.session_id, open_note=NOTE)

    assert "decided on your comments" not in seen[1]["messages"][-1]["content"]  # not in this prompt
    assert [a["id"] for a in hers_left()] == [root["id"]]  # so it is kept to be told in the next


def test_a_turn_that_fails_leaves_the_decided_comment_to_be_told_next_time(monkeypatch):
    model_that(monkeypatch, ModelReply("hello", 5))
    sid, root = decided_after_a_first_turn(monkeypatch, LOCAL)

    def broken(messages, **kwargs):
        raise turn.EngineModelError("down")

    monkeypatch.setattr(turn.model_mod, "call_model", broken)
    with pytest.raises(turn.EngineModelError):
        turn.run_turn("samantha", "next", model=LOCAL, session_id=sid, open_note=NOTE)

    assert [a["id"] for a in hers_left()] == [root["id"]]


def test_a_cloud_model_that_may_not_see_comments_is_not_told_and_nothing_is_removed(monkeypatch):
    sharing.set_approved(sharing.OPEN_NOTE, True)
    model_that(monkeypatch, ModelReply("hello", 5), ModelReply("ok", 5))
    sid, root = decided_after_a_first_turn(monkeypatch, CLOUD)

    turn.run_turn("samantha", "next", model=CLOUD, session_id=sid, open_note=NOTE)

    assert [a["id"] for a in hers_left()] == [root["id"]]


def test_only_the_decided_comment_goes_and_not_another_on_the_same_words(monkeypatch):
    model_that(monkeypatch, ModelReply("hello", 5), ModelReply("ok", 5))
    sid, decided = decided_after_a_first_turn(monkeypatch, LOCAL)
    other = note_changes.annotate("samantha", NOTE.path, NOTE.text, quote="three times", text="And in winter?", author="persona")
    mine = note_changes.annotate("samantha", NOTE.path, NOTE.text, quote="three times", text="My own note.", author="user")

    turn.run_turn("samantha", "next", model=LOCAL, session_id=sid, open_note=NOTE)

    left = {a["id"] for a in store.read("samantha", NOTE.path)["annotations"]}
    assert decided["id"] not in left and {other["id"], mine["id"]} <= left


def test_a_scheduled_run_is_told_nobody_is_there_but_the_search_and_the_conversation_keep_the_jobs_own_words(monkeypatch):
    seen = model_that(monkeypatch, ModelReply("Hi", 5))

    result = turn.run_turn("samantha", "Draft my weekly note.", model=LOCAL, edits=True, unattended=True)

    sent = seen[0]["messages"][-1]["content"]
    assert turn.UNATTENDED in sent and sent.index(turn.UNATTENDED) < sent.index("Draft my weekly note.")
    from sympose.engine import session
    saved = session.load_session("samantha", result.session_id)
    assert session.history_as_messages(saved)[0]["content"] == "Draft my weekly note."


def test_a_turn_sends_only_as_many_earlier_turns_as_it_is_given_and_a_scheduled_run_is_told_not_to_trust_them(monkeypatch):
    seen = model_that(monkeypatch, *[ModelReply(f"reply {i}", 5) for i in range(4)])
    first = turn.run_turn("samantha", "run 0", model=LOCAL, edits=True, unattended=True)
    for i in (1, 2):
        turn.run_turn("samantha", f"run {i}", session_id=first.session_id, model=LOCAL, edits=True, unattended=True)

    turn.run_turn("samantha", "run 3", session_id=first.session_id, model=LOCAL, edits=True, unattended=True, history_turns=2)

    sent = [m["content"] for m in seen[-1]["messages"]]
    assert any(text == "run 2" for text in sent) and any(text == "run 1" for text in sent)
    assert not any(text == "run 0" for text in sent)
    assert "not facts about the notes" in turn.UNATTENDED


def test_an_ordinary_turn_is_not_told_it_is_unattended(monkeypatch):
    seen = model_that(monkeypatch, ModelReply("Hi", 5))

    turn.run_turn("samantha", "Draft my weekly note.", model=LOCAL, edits=True)

    assert turn.UNATTENDED not in seen[0]["messages"][-1]["content"]


def test_a_scheduled_run_whose_tools_are_refused_is_still_told_it_is_unattended_on_the_retry(monkeypatch):
    sharing.set_approved(sharing.OPEN_NOTE, True)
    from sympose.engine import lookup
    sent = []

    def call_model(messages, model=None, **kwargs):
        if kwargs.get("tools"):
            raise lookup.ToolsRefused("no")
        sent.append(messages[-1]["content"])
        return ModelReply("ok", 5)

    monkeypatch.setattr(turn.model_mod, "call_model", call_model)
    monkeypatch.setattr(lookup.model_mod, "call_model", call_model, raising=False)

    turn.run_turn("samantha", "Draft my weekly note.", model=CLOUD, edits=True, unattended=True)

    assert sent and turn.UNATTENDED in sent[-1]


def test_only_a_scheduled_run_asks_for_the_lookups_of_an_unattended_turn(monkeypatch):
    model_that(monkeypatch, ModelReply("Hi", 5), ModelReply("Hi", 5))
    asked = []
    real = turn.persona_tools.resolve

    def resolve(*args, **kwargs):
        asked.append(args[6] if len(args) > 6 else kwargs.get("unattended", False))
        return real(*args, **kwargs)

    monkeypatch.setattr(turn.persona_tools, "resolve", resolve)

    turn.run_turn("samantha", "Draft my weekly note.", model=LOCAL, edits=True, unattended=True)
    turn.run_turn("samantha", "Draft my weekly note.", model=LOCAL, edits=True)

    assert asked == [True, False]
