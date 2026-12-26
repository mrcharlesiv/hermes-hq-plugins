"""show_first: a clarify about a picture the bot made waits until the picture is in the chat. Run from the plugin
folder: ``~/.hermes/hermes-agent/venv/bin/python -m pytest -q test_show_first.py``."""
import importlib.util
import os
import time
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location("show_first_under_test", Path(__file__).with_name("show_first.py"))
show_first = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(show_first)


@pytest.fixture(autouse=True)
def _clean():
    show_first._turns.clear()
    yield
    show_first._turns.clear()


@pytest.fixture
def mock(tmp_path):
    path = tmp_path / "mock.png"
    path.write_bytes(b"\x89PNG")
    return str(path)


def _ask():
    return {"questions": [{"question": "A or B?", "choices": ["A", "B"]}]}


def test_clarify_after_looking_at_own_mock_is_held_with_the_media_line(mock):
    show_first.note_turn("s")
    assert show_first.check("vision_analyze", {"image_url": mock, "question": "ok?"}, "s") is None
    verdict = show_first.check("clarify", _ask(), "s")
    assert verdict["action"] == "block"
    assert f"MEDIA:{mock}" in verdict["message"]


def _context():
    return "Option A keeps the shared queue with zero setup; Option B starts a dedicated fast worker."


def test_a_second_try_after_a_picture_hold_needs_visible_words(mock):
    show_first.check("vision_analyze", {"image_url": mock}, "s")
    assert show_first.check("clarify", _ask(), "s")["action"] == "block"
    show_first.check("vision_analyze", {"image_url": mock}, "s")
    verdict = show_first.check("clarify", _ask(), "s")
    assert verdict["action"] == "block" and "Still no visible context" in verdict["message"]

    # Posting the picture with an explanation after the hold lets the question through.
    show_first.note_turn("s")
    show_first.check("vision_analyze", {"image_url": mock}, "s")
    assert show_first.check("clarify", _ask(), "s")["action"] == "block"
    show_first.note_text("s", f"{_context()}\nMEDIA:{mock}")
    assert show_first.check("clarify", _ask(), "s") is None


def test_media_line_and_context_in_the_bots_words_lets_the_question_through(mock):
    show_first.check("vision_analyze", {"image_url": mock}, "s")
    show_first.note_text("s", f"Here are both layout options — A keeps the compact bar, B adds the full header:\nMEDIA:{mock}")
    assert show_first.check("clarify", _ask(), "s") is None


def test_media_line_without_prose_still_holds_for_context(mock):
    show_first.check("vision_analyze", {"image_url": mock}, "s")
    show_first.note_text("s", f"Here:\nMEDIA:{mock}")
    verdict = show_first.check("clarify", _ask(), "s")
    assert verdict and verdict["action"] == "block" and "Context not shown yet" in verdict["message"]
    assert "MEDIA:" not in verdict["message"]


def test_preview_directive_and_desktop_preview_count_as_shown(mock):
    show_first.check("vision_analyze", {"image_url": mock}, "s")
    show_first.note_text("s", f'{_context()}\n::preview{{file="/tmp/x.html"}}')
    assert show_first.check("clarify", _ask(), "s") is None
    show_first.note_turn("s")
    show_first.check("vision_analyze", {"image_url": mock}, "s")
    show_first.check("desktop_preview", {"action": "open"}, "s")
    show_first.note_text("s", _context())
    assert show_first.check("clarify", _ask(), "s") is None


def test_words_without_a_picture_do_not_count(mock):
    show_first.check("vision_analyze", {"image_url": mock}, "s")
    show_first.note_text("s", "Let me ask you which layout you want to ship first.")
    verdict = show_first.check("clarify", _ask(), "s")
    assert verdict["action"] == "block" and f"MEDIA:{mock}" in verdict["message"]


def test_a_picture_the_person_sent_is_not_held_for_media(tmp_path):
    theirs = tmp_path / ".dispatch-attachments" / "abc" / "photo.jpg"
    theirs.parent.mkdir(parents=True)
    theirs.write_bytes(b"x")
    show_first.check("vision_analyze", {"image_url": str(theirs)}, "s")
    show_first.note_text("s", _context())
    assert show_first.check("clarify", _ask(), "s") is None


def test_an_old_file_or_a_web_image_is_not_held_for_media(tmp_path, mock):
    old = tmp_path / "old.png"
    old.write_bytes(b"x")
    past = time.time() - show_first.FRESH_SECONDS - 60
    os.utime(old, (past, past))
    show_first.check("vision_analyze", {"image_url": str(old)}, "s")
    show_first.check("vision_analyze", {"image_url": "https://example.com/a.png"}, "s")
    show_first.check("vision_analyze", {"image_url": "/nope/missing.png"}, "s")
    show_first.note_text("s", _context())
    assert show_first.check("clarify", _ask(), "s") is None


def test_a_new_turn_starts_clean_and_sessions_are_apart(mock):
    show_first.check("vision_analyze", {"image_url": mock}, "s")
    show_first.note_turn("s")
    show_first.note_text("s", _context())
    assert show_first.check("clarify", _ask(), "s") is None
    show_first.check("vision_analyze", {"image_url": mock}, "other")
    assert show_first.check("clarify", _ask(), "s") is None
    verdict = show_first.check("clarify", _ask(), "other")
    assert verdict["action"] == "block" and f"MEDIA:{mock}" in verdict["message"]


def test_only_the_latest_three_pictures_are_named(tmp_path):
    for i in range(5):
        p = tmp_path / f"m{i}.png"
        p.write_bytes(b"x")
        show_first.check("vision_analyze", {"image_url": str(p)}, "s")
    message = show_first.check("clarify", _ask(), "s")["message"]
    assert message.count("MEDIA:") == 3 and "m4.png" in message and "m1.png" not in message


def test_other_tools_and_bad_args_never_raise():
    assert show_first.check("terminal", None, None) is None
    assert show_first.check("vision_analyze", {"image_url": 7}, None) is None
    show_first.note_text(None, None)
    assert show_first.check("clarify", "junk", None) is None


def test_clarify_after_bot_exchange_requires_context_first():
    history = [
        {"role": "user", "content": "Can we put the rollout on a faster runner?"},
        {"role": "user", "content": "Message from 🤖 Otto (@otto): Dedicated workers halve cold-start latency."},
    ]
    show_first.note_turn("s", user_message="Message from 🤖 Otto (@otto): Dedicated workers halve cold-start latency.",
                         conversation_history=history)
    verdict = show_first.check("clarify", _ask(), "s")
    assert verdict and verdict["action"] == "block" and "Context not shown yet" in verdict["message"]

    # Once the bot writes the context in chat, clarify passes right through.
    show_first.note_turn("s", user_message="Can we put the rollout on a faster runner?", conversation_history=history)
    show_first.note_text("s", "Otto checked the runners: Option A keeps the shared pool, while Option B adds a fast worker.")
    assert show_first.check("clarify", _ask(), "s") is None

    # Same-turn message_agent / delegate_task also requires context before clarify.
    show_first.note_turn("s", user_message="Check with Otto", conversation_history=[])
    assert show_first.check("message_agent", {"target": "otto", "message": "status?"}, "s") is None
    assert show_first.check("clarify", _ask(), "s")["action"] == "block"


def test_cold_explain_choice_or_disagreement_is_held_until_explained():
    show_first.note_turn("s", user_message="Set up the runner", conversation_history=[])
    explain_choice_args = {
        "questions": [{
            "question": "Otto and I disagree on how to run it.",
            "choices": ["Use Otto's way", "Explain both to me"],
        }]
    }
    verdict = show_first.check("clarify", explain_choice_args, "s")
    assert verdict and verdict["action"] == "block"
    # Asking again with nothing new to read doesn't get the card through.
    again = show_first.check("clarify", explain_choice_args, "s")
    assert again and again["action"] == "block" and "Still no visible context" in again["message"]


def test_a_second_try_without_new_words_ends_the_turn_in_plain_text():
    show_first.note_turn("s", user_message="Have a look at this", conversation_history=[])
    show_first.note_text("s", "The result is clear. I'll just verify two more things in today's code.")
    show_first.check("terminal", {"command": "ls"}, "s")
    assert "Context not shown yet" in show_first.check("clarify", _ask(), "s")["message"]
    # The bot's explanation stayed in its thinking, so nothing visible came between the two tries.
    second = show_first.check("clarify", _ask(), "s")
    assert second["action"] == "block"
    assert "Do not call clarify again in this turn" in second["message"] and "normal reply in chat" in second["message"]


def test_the_bot_is_never_stuck_after_the_second_refusal():
    show_first.note_turn("s", user_message="Have a look at this", conversation_history=[])
    assert show_first.check("clarify", _ask(), "s")["action"] == "block"
    assert show_first.check("clarify", _ask(), "s")["action"] == "block"
    # Only the card is refused: other tools still run and the bot can finish its reply in text.
    assert show_first.check("terminal", {"command": "ls"}, "s") is None
    assert show_first.check("read_file", {"path": "/tmp/x"}, "s") is None
    show_first.note_text("s", _context() + " I recommend B. Which one do you want?")
    assert show_first.check("clarify", _ask(), "s")["action"] == "block", "the question is already in the text"
    # The refusal ends with the turn: once the person replies, an explained question gets its card again.
    show_first.note_turn("s", user_message="B, please", conversation_history=[])
    show_first.note_text("s", "B needs a region: US East is closest to your server, EU West is cheaper.")
    assert show_first.check("clarify", _ask(), "s") is None


def test_explaining_after_the_first_refusal_still_gets_the_card():
    show_first.note_turn("s", user_message="Have a look at this", conversation_history=[])
    assert show_first.check("clarify", _ask(), "s")["action"] == "block"
    show_first.note_text("s", _context())
    # More work after the explanation is a first refusal again, not the final one.
    show_first.check("terminal", {"command": "ls"}, "s")
    assert "Context not shown yet" in show_first.check("clarify", _ask(), "s")["message"]
    show_first.note_text("s", "The check passed, so both options work; B is faster and costs nothing extra.")
    assert show_first.check("clarify", _ask(), "s") is None


def test_skipped_or_explain_clarify_result_blocks_chained_clarify_across_turns():
    import json

    show_first.note_turn("s", user_message="Configure the runner", conversation_history=[])
    explain_result = json.dumps({
        "questions": [],
        "responses": [{
            "qid": "q0",
            "question": "Which runner setup do you want?",
            "status": "answered",
            "user_response": "Please explain the context and options in chat first before asking me to choose.",
        }],
        "answered_count": 1,
        "outcome": "submitted",
    })
    transformed = show_first.note_clarify_result("s", explain_result)
    assert transformed is not None
    parsed = json.loads(transformed)
    assert parsed["outcome"] == "submitted" and len(parsed["responses"]) == 1
    assert "plain chat text" in parsed["assistant_note"].lower()

    # Immediate chained clarify without writing explanation in chat is blocked — and stays blocked for the whole turn
    # (no second-try loophole) so the bot finishes with a plain-text explanation in chat.
    chained = show_first.check("clarify", _ask(), "s")
    assert chained and chained["action"] == "block" and "Do not open a clarify card in this turn" in chained["message"]
    assert show_first.check("clarify", _ask(), "s")["action"] == "block"
    show_first.note_text("s", "Option A reuses your existing shared pool with zero setup; Option B runs a dedicated fast worker.")
    assert show_first.check("clarify", _ask(), "s")["action"] == "block"

    # On the next normal turn (once the user has read the explanation and answers), writing brief context lets clarify through.
    show_first.note_turn("s", user_message="Let's go ahead and pick one", conversation_history=[])
    show_first.note_text("s", "Here are the two runner options we discussed so you can pick the one you want.")
    assert show_first.check("clarify", _ask(), "s") is None

    # Skipping a card also blocks clarify for the rest of that turn and carries needs_explanation into the next turn;
    # and if the user's next message explicitly asks for context, clarify is blocked for that whole turn too.
    cancelled_result = json.dumps({"questions": [], "responses": [{"qid": "q0", "status": "unanswered"}], "outcome": "cancelled"})
    updated_cancel = show_first.note_clarify_result("s", cancelled_result)
    assert "skipped" in json.loads(updated_cancel)["assistant_note"]
    assert show_first.check("clarify", _ask(), "s")["action"] == "block"
    show_first.note_turn("s", user_message="Give me the context", conversation_history=[])
    assert show_first.check("clarify", _ask(), "s")["action"] == "block"
    show_first.note_text("s", "Here is the full context on the two runner setups before you pick one.")
    assert show_first.check("clarify", _ask(), "s")["action"] == "block"


def test_background_handoff_turn_and_gateway_context_attach():
    # Exact shape of a gateway background-process hand-off turn where conversation_history ended with an earlier reply:
    earlier = [{"role": "assistant", "content": "That works, but there is one blocker on the server; asking Otto now."}]
    handoff = "[IMPORTANT: Background process proc_123 completed normally (exit code 0).\nCommand: python3 dm.py]"
    show_first.note_turn("s", user_message=handoff, conversation_history=earlier)
    # Cold clarify on step 1 is held even though `earlier` ended with >= 40 chars of assistant prose.
    first = show_first.check("clarify", _ask(), "s")
    assert first and first["action"] == "block" and "Context not shown yet" in first["message"]
    # Once the bot writes the explanation, clarify passes AND take_gateway_context returns those words for the card.
    explanation = "Otto recommends a route-table code fix; I can also set a one-line override with a 30-second restart."
    show_first.note_text("s", explanation)
    assert show_first.check("clarify", _ask(), "s") is None
    assert show_first.take_gateway_context("s") == explanation
    assert show_first.take_gateway_context("s") == ""


def test_cold_clarify_on_normal_turn_always_requires_context_first():
    show_first.note_turn("s", user_message="Is there another way to get that data?", conversation_history=[])
    ask = {"questions": [{"question": "Want me to set up ExampleFeed?", "choices": ["Yes — free key", "Not yet"]}]}
    verdict = show_first.check("clarify", ask, "s")
    assert verdict and verdict["action"] == "block" and "Context not shown yet" in verdict["message"]

    # Writing visible context clears the hold and lets clarify through immediately.
    show_first.note_text("s", "I found ExampleFeed — it offers a free API key for testing and a paid tier for history.")
    assert show_first.check("clarify", ask, "s") is None


def test_research_tools_require_fresh_context_even_if_bot_spoke_before_searching():
    show_first.note_turn("s", user_message="Is there another place to get the data?", conversation_history=[])
    # Bot narrates before searching, then silently runs web_search / web_extract and calls clarify without summarizing findings.
    show_first.note_text("s", "Let me search for self-serve data providers that do not need a sales quote.")
    assert show_first.check("web_search", {"query": "example api pricing"}, "s") is None
    assert show_first.check("web_extract", {"urls": ["https://example.com/pricing"]}, "s") is None

    ask = {"questions": [{"question": "Want me to set up ExampleFeed?", "choices": ["Free key", "Paid tier", "Not yet"]}]}
    verdict = show_first.check("clarify", ask, "s")
    assert verdict and verdict["action"] == "block" and "Context not shown yet" in verdict["message"]

    # Once the bot explains what it found, clarify passes right through.
    show_first.note_text("s", "ExampleFeed has a free self-serve key for daily checks and a paid plan for full history.")
    assert show_first.check("clarify", ask, "s") is None


def test_schema_lookup_tools_do_not_invalidate_written_context():
    show_first.note_turn("s", user_message="Set up the feed", conversation_history=[])
    show_first.note_text("s", "ExampleFeed has a free starter tier and a paid tier with full historical backfill.")
    assert show_first.check("tool_describe", {"tools": ["clarify"]}, "s") is None
    assert show_first.check("tool_search", {"query": "clarify"}, "s") is None
    assert show_first.check("clarify", _ask(), "s") is None


def test_hidden_think_blocks_do_not_count_as_visible_context():
    show_first.note_turn("s", user_message="Any other source?", conversation_history=[])
    show_first.note_text(
        "s",
        "<think>I found ExampleFeed with a free tier and a paid tier, so I will ask the user if they want it.</think>",
    )
    verdict = show_first.check("clarify", _ask(), "s")
    assert verdict and verdict["action"] == "block" and "Context not shown yet" in verdict["message"]

    # Visible prose outside <think> counts.
    show_first.note_text(
        "s",
        "<think>Explain clearly.</think>\nI found ExampleFeed — free key for basic checks, paid tier for full history.",
    )
    assert show_first.check("clarify", _ask(), "s") is None


def test_second_clarify_in_same_turn_requires_context_again():
    import json

    show_first.note_turn("s", user_message="Configure the feed", conversation_history=[])
    show_first.note_text("s", "ExampleFeed has a free tier and a paid tier with historical data.")
    assert show_first.check("clarify", _ask(), "s") is None

    answered = json.dumps({
        "outcome": "submitted",
        "responses": [{"qid": "q0", "question": "A or B?", "status": "answered", "user_response": "A"}],
    })
    assert show_first.note_clarify_result("s", answered) is None

    # A follow-up clarify in the same turn must also give context first.
    followup = {"questions": [{"question": "Which region?", "choices": ["US East", "EU West"]}]}
    verdict = show_first.check("clarify", followup, "s")
    assert verdict and verdict["action"] == "block" and "Context not shown yet" in verdict["message"]

    show_first.note_text("s", "Next, pick which region to store the synced data in — US East is closest to your server.")
    assert show_first.check("clarify", followup, "s") is None


def test_explicit_context_recovers_even_after_second_context_refusal():
    show_first.note_turn("s", user_message="Set up the runner", conversation_history=[])
    assert show_first.check("clarify", _ask(), "s")["action"] == "block"
    assert show_first.check("clarify", _ask(), "s")["action"] == "block"
    assert show_first.check("clarify", {**_ask(), "context": "Here are the options."}, "s") is None
