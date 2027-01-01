import json
import sys
from decimal import Decimal

import pytest
from conftest import make_email
from fake_claude import BadRequestError, FakeClient, message, no_credit, no_sleep

from opsagent import pipeline, store
from opsagent.budget import Budget, worst_case
from opsagent.modelcall import ProviderStopped, out_of_credit
from opsagent.prompt import BRIEF, SYSTEM
from opsagent.providers.hosted import EXTRACTION_SCHEMA, ClaudeProvider, NoAnswer, claude_settings
from opsagent.recorded import RecordingProvider, ReplayProvider
from opsagent.schemas import Extraction

OPTIONS = {"model": "m-1", "effort": "medium", "schema": EXTRACTION_SCHEMA, "system_suffix": BRIEF}
LEAD = json.dumps({**dict.fromkeys(EXTRACTION_SCHEMA["properties"]), "category": "lead", "confidence": 0.9,
                   "suspected_injection": False, "interest": "safety gloves", "wants": "Prices for safety gloves",
                   "urgency": "high", "missing": ["the quantity"], "draft_reply": "Hello Ann,\nhow many do you need?"})
EMAIL = make_email("Please quote safety gloves.", subject="Quote")
OTHER = make_email("Please quote safety gloves today.", subject="Quote", id="t-2")


def recording(tmp_path, client, limit=5):
    return RecordingProvider(ClaudeProvider(client=client, **OPTIONS), tmp_path / "raw.jsonl", "B",
                             Budget(tmp_path / "budget.db", limit, per="all"))


def run_all(emails, provider, conn):
    """As the comparison does it: the provider is told which email comes next."""
    out = []
    for email in emails:
        provider.start(email.id)
        out.append(pipeline.run([email], provider, conn, sleep=no_sleep))
    return out


def lines(tmp_path):
    path = tmp_path / "raw.jsonl"
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


# the provider's options

def test_without_options_the_request_is_as_before():
    client = FakeClient(message("hi"))
    assert ClaudeProvider(client=client, model="m-1").complete("sys", "usr") == "hi"
    assert client.requests == [{"model": "m-1", "max_tokens": 2000, "system": "sys",
                                "messages": [{"role": "user", "content": "usr"}]}]


def test_request_shape_with_options():
    client = FakeClient(message())
    provider = ClaudeProvider(client=client, **OPTIONS)
    provider.complete("sys", "usr")
    sent = client.requests[0]
    assert sent["output_config"] == {"effort": "medium", "format": {"type": "json_schema", "schema": EXTRACTION_SCHEMA}}
    assert sent["system"] == "sys" + BRIEF
    assert not {"temperature", "top_p", "top_k", "thinking", "tool_choice", "tools"} & set(sent)
    assert provider.settings == claude_settings(**OPTIONS)
    assert provider.last == {"text": "{}", "usage": {"input_tokens": 100, "output_tokens": 50},
                             "stop_reason": "end_turn", "model": "m-1"}


@pytest.mark.parametrize("stop", ["refusal", "max_tokens", "schema_enforcement_failed"])
def test_a_reply_that_is_no_answer_raises_and_is_kept_in_last(stop):
    provider = ClaudeProvider(client=FakeClient(message("part", stop=stop)), model="m-1")
    with pytest.raises(NoAnswer, match=stop):
        provider.complete("sys", "usr")
    assert provider.last["stop_reason"] == stop and provider.last["text"] == "part"


def test_last_is_cleared_when_a_call_gets_no_reply():
    provider = ClaudeProvider(client=FakeClient(message(), TimeoutError()), model="m-1")
    provider.complete("sys", "usr")
    with pytest.raises(TimeoutError):
        provider.complete("sys", "usr")
    assert provider.last is None


def test_the_schema_mirrors_extraction():
    assert list(EXTRACTION_SCHEMA["properties"]) == list(Extraction.model_fields) == EXTRACTION_SCHEMA["required"]
    assert EXTRACTION_SCHEMA["additionalProperties"] is False
    ours = Extraction.model_json_schema()["properties"]
    for name, prop in EXTRACTION_SCHEMA["properties"].items():
        def values(p):
            return next((q["enum"] for q in (p, *p.get("anyOf", ())) if "enum" in q), None)
        assert values(prop) == values(ours[name]), name


# recording

def test_a_call_is_recorded_settled_and_not_made_again(tmp_path, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-very-secret")
    client = FakeClient(message(LEAD))
    provider = recording(tmp_path, client)
    provider.start("t-1")
    assert provider.complete(SYSTEM, "usr") == LEAD
    assert provider.budget.spent() == Decimal("0.0014")     # 100 tokens in, 50 out
    row, = lines(tmp_path)
    assert (row["arm"], row["message_id"], row["stop_reason"], row["served_model"]) == ("B", "t-1", "end_turn", "m-1")
    assert provider.calls[0]["usage"] == {"input_tokens": 100, "output_tokens": 50}
    assert "sk-very-secret" not in (tmp_path / "raw.jsonl").read_text()

    again = FakeClient(AssertionError("no call expected"))
    resumed = recording(tmp_path, again)
    resumed.start("t-1")
    assert resumed.complete(SYSTEM, "usr") == LEAD
    assert again.requests == [] and resumed.budget.spent() == Decimal("0.0014")


def test_the_budget_is_reserved_before_the_call(tmp_path):
    seen = []
    provider = recording(tmp_path, FakeClient(message()))
    create = provider.inner._client.create
    provider.inner._client.create = lambda **kw: seen.append(provider.budget.spent()) or create(**kw)
    provider.complete("sys", "usr")
    worst = worst_case("sys" + BRIEF, "usr", 2000, EXTRACTION_SCHEMA)
    assert seen == [worst] and provider.budget.spent() < worst


def test_a_reply_without_usage_costs_the_worst_case(tmp_path):
    provider = recording(tmp_path, FakeClient(message(usage=None)))
    provider.complete("sys", "usr")
    assert provider.budget.spent() == worst_case("sys" + BRIEF, "usr", 2000, EXTRACTION_SCHEMA)


def test_an_identical_repair_prompt_gets_its_own_reply(tmp_path):
    provider = recording(tmp_path, FakeClient(message("one"), message("two")))
    provider.start("t-1")
    assert [provider.complete("s", "u"), provider.complete("s", "u")] == ["one", "two"]
    replay = ReplayProvider(tmp_path / "raw.jsonl", "B", claude_settings(**OPTIONS))
    replay.start("t-1")
    assert [replay.complete("s", "u"), replay.complete("s", "u")] == ["one", "two"]


def test_a_refusal_is_recorded_goes_to_review_and_is_not_retried(tmp_path, conn):
    client = FakeClient(message("", stop="refusal"))
    run_all([EMAIL], recording(tmp_path, client), conn)
    assert len(client.requests) == len(lines(tmp_path)) == 1
    record = store.stored_record(conn, EMAIL.message_hash)
    assert record["status"] == "needs_review" and "refusal" in record["notes_json"]


def test_an_outage_is_not_recorded_and_is_tried_again(tmp_path, conn):
    provider = recording(tmp_path, FakeClient(TimeoutError(), TimeoutError(), TimeoutError(), message(LEAD)))
    first, second = run_all([EMAIL, EMAIL], provider, conn)
    assert (first.new, first.left_for_next_run, second.new) == (0, 1, 1)
    assert len(lines(tmp_path)) == 1


def test_an_answer_by_another_model_is_void(tmp_path):
    provider = recording(tmp_path, FakeClient(message(model="m-2"), message(model="m-1-20260101")))
    with pytest.raises(NoAnswer, match="void"):
        provider.complete("s", "one")
    assert provider.complete("s", "two") == "{}"            # the dated name of the same model
    assert lines(tmp_path)[0]["served_model"] == "m-2"


def test_a_line_cut_short_is_made_again_and_hurts_no_other(tmp_path):
    (tmp_path / "raw.jsonl").write_text('{"arm": "B", "mess')
    recording(tmp_path, FakeClient(message("one"))).complete("s", "u")
    resumed = recording(tmp_path, FakeClient(AssertionError()))
    assert resumed.complete("s", "u") == "one"


# what stops a run

def test_no_credit_is_told_from_a_bad_request():
    assert out_of_credit(no_credit())
    assert not out_of_credit(BadRequestError("messages: too long"))
    assert not out_of_credit(NoAnswer("credit balance is too low"))


def test_no_credit_stops_the_run_and_files_nothing(tmp_path, conn):
    client = FakeClient(no_credit())
    provider = recording(tmp_path, client)
    stats = pipeline.run([EMAIL, OTHER], provider, conn, sleep=no_sleep)
    assert "credit" in stats.stopped and stats.left_for_next_run == 1 and stats.new == 0
    assert len(client.requests) == 1 and lines(tmp_path) == []
    assert store.summary(conn)["records"] == 0


def test_an_empty_budget_stops_the_run_before_the_call(tmp_path, conn):
    client = FakeClient(message(LEAD))
    stats = pipeline.run([EMAIL, OTHER], recording(tmp_path, client, limit="0.01"), conn, sleep=no_sleep)
    assert "budget" in stats.stopped and stats.new == 0
    assert client.requests == [] and store.summary(conn)["records"] == 0


def test_a_request_the_api_refuses_stops_the_comparison(tmp_path):
    provider = recording(tmp_path, FakeClient(BadRequestError("output_config: unknown field")))
    with pytest.raises(ProviderStopped, match="unknown field"):
        provider.complete("s", "u")
    assert lines(tmp_path) == []


# replay

def _stored(conn):
    rows = conn.execute("SELECT r.message_id, r.category, r.status, r.fields_json, b.brief_json, a.action_type, a.status"
                        " FROM records r JOIN briefs b USING (message_hash) LEFT JOIN actions a USING (message_hash)"
                        " ORDER BY r.message_id")
    return [tuple(row) for row in rows]


def test_replay_gives_the_same_result_without_a_key_or_the_sdk(tmp_path, conn, monkeypatch):
    run_all([EMAIL, OTHER], recording(tmp_path, FakeClient(message("not json"), message(LEAD))), conn)
    assert len(lines(tmp_path)) == 3                        # the first email needed a repair
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setitem(sys.modules, "anthropic", None)     # importing it now fails
    fresh = store.connect(":memory:")
    run_all([EMAIL, OTHER], ReplayProvider(tmp_path / "raw.jsonl", "B", claude_settings(**OPTIONS)), fresh)
    assert _stored(fresh) == _stored(conn) and len(_stored(fresh)) == 2
    fresh.close()


def test_replay_stops_on_a_missing_reply_and_keeps_the_arms_apart(tmp_path):
    recording(tmp_path, FakeClient(message())).complete("s", "u")
    for arm, user in (("A", "u"), ("B", "other")):
        with pytest.raises(ProviderStopped, match="no reply"):
            ReplayProvider(tmp_path / "raw.jsonl", arm, claude_settings(**OPTIONS)).complete("s", user)
