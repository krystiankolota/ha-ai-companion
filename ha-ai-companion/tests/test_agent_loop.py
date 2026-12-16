"""Deterministic agent-loop tests: a scripted fake OpenAI client drives chat_stream()."""
import asyncio
import json
from types import SimpleNamespace as NS
from unittest.mock import MagicMock

import pytest

from src.agents.agent_system import AgentSystem

AUTOMATIONS = """\
- id: '1'
  alias: Morning light
  trigger:
    - platform: time
      at: '07:00:00'
  action:
    - service: light.turn_on
      target:
        entity_id: light.kitchen
"""


def _chunk(content=None, tool_calls=None, finish=None, usage=None):
    choices = [] if usage else [NS(delta=NS(content=content, tool_calls=tool_calls), finish_reason=finish)]
    return NS(choices=choices, usage=usage)


def _tool_call(name, args, idx=0, cid="call_1"):
    raw = args if isinstance(args, str) else json.dumps(args)
    return [NS(index=idx, id=cid, type="function", function=NS(name=name, arguments=raw))]


class _Stream:
    def __init__(self, chunks):
        self._it = iter(chunks)

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            return next(self._it)
        except StopIteration:
            raise StopAsyncIteration


class FakeClient:
    """Each create() call pops the next scripted response (a list of chunks)."""

    def __init__(self, script, reject_usage_once=False):
        self.script, self.requests, self._reject = list(script), [], reject_usage_once
        self.base_url = "https://openrouter.ai/api/v1"
        self.chat = NS(completions=NS(create=self._create))

    async def _create(self, **params):
        self.requests.append(params)
        if self._reject and "stream_options" in params:
            self._reject = False
            raise Exception("unknown parameter: stream_options")
        usage = NS(prompt_tokens=100, completion_tokens=10, total_tokens=110, prompt_tokens_details=None)
        return _Stream(self.script.pop(0) + [_chunk(usage=usage)])


def _final(text="Done."):
    return [_chunk(content=text), _chunk(finish="stop")]


def _call(name, args, cid="call_1"):
    return [_chunk(tool_calls=_tool_call(name, args, cid=cid)), _chunk(finish="tool_calls")]


@pytest.fixture
def agent(monkeypatch, tmp_path):
    """Factory: AgentSystem must be built inside the running loop (py3.9 asyncio.Lock)."""
    monkeypatch.setenv("OPENAI_API_KEY", "test")
    monkeypatch.setenv("OPENAI_API_URL", "https://openrouter.ai/api/v1")
    monkeypatch.setenv("OPENAI_MODEL", "openai/gpt-6.1-sol")
    for k in ("FAST_MODEL", "RESEARCH_MODEL", "SUGGESTION_MODEL", "REASONING_MODEL", "CONFIG_MODEL"):
        monkeypatch.delenv(k, raising=False)
    cm = MagicMock()
    files = {"automations.yaml": AUTOMATIONS}

    async def read_file_raw(path, allow_missing=True):
        return files.get(path)

    cm.read_file_raw = read_file_raw
    cm.hass = None

    async def _no_topology(*_a, **_k):
        return ""

    def make(**attrs):
        a = AgentSystem(cm)
        a._build_home_topology = _no_topology
        for k, v in attrs.items():
            setattr(a, k, v)
        return a

    return make


def _run(make, script, msg="change it", attrs=None, **kw):
    fake = FakeClient(script, **kw)

    async def go():
        a = make(**(attrs or {}))
        a.client = a.suggestion_client = a.config_client = fake
        return [e async for e in a.chat_stream(msg, [], session_id="sess-1")]

    events = asyncio.run(go())
    return fake, events, [e["event"] for e in events]


def test_tool_then_final_answer(agent):
    fake, events, kinds = _run(agent, [
        _call("patch_config_block", {"file_path": "automations.yaml", "anchor": "automations[alias=morning LIGHT]",
                                     "new_block": "id: '1'\nalias: Morning light\ntrigger: []\naction: []\n"}),
        _final("Proposed."),
    ])
    assert "error" not in kinds, events
    assert "tool_call" in kinds and "tool_result" in kinds and kinds[-1] == "complete"
    tool_msgs = [m for m in fake.requests[1]["messages"] if m.get("role") == "tool"]
    assert tool_msgs and '"success": true' in json.dumps(tool_msgs[-1]).replace("\\", "").lower()
    assert len(fake.requests) == 2


def test_invalid_tool_json_does_not_crash(agent):
    fake, events, kinds = _run(agent, [
        _call("patch_config_key", '{"file_path": "automations.yaml", "key_path": "a"b"}'),
        _final("Sorry, retrying differently."),
    ])
    assert "error" not in kinds, events
    assert kinds[-1] == "complete"
    sent = json.dumps(fake.requests[1]["messages"])
    assert "Malformed" in sent or "malformed" in sent


def test_usage_rejection_keeps_session_routing(agent):
    st = "stream_options"
    fake, _, kinds = _run(agent, [_final()], reject_usage_once=True,
                          attrs={"usage_tracking": st, "config_usage_tracking": st, "suggestion_usage_tracking": st})
    assert kinds[-1] == "complete"
    retry = fake.requests[-1]
    assert len(fake.requests) == 2 and "stream_options" in fake.requests[0]
    assert "stream_options" not in retry
    assert retry.get("extra_body", {}).get("session_id") == "sess-1"


def test_prefix_stable_and_context_in_user_message(agent):
    fake1, _, _ = _run(agent, [_final()], msg="first question")
    fake2, _, _ = _run(agent, [_final()], msg="another question")
    r1, r2 = fake1.requests[0], fake2.requests[0]
    # Cache prefix: system message and tool schemas byte-identical across turns.
    assert json.dumps(r1["messages"][0]) == json.dumps(r2["messages"][0])
    assert json.dumps(r1.get("tools")) == json.dumps(r2.get("tools"))
    user = r2["messages"][-1]
    assert user["role"] == "user" and user["content"].startswith("another question")
    assert user["content"].rstrip().endswith("</context>")


def test_cap_tool_result_only_for_listing_tools(monkeypatch):
    from src.agents.agent_system import _cap_tool_result
    monkeypatch.setenv("TOOL_RESULT_MAX_CHARS", "100")
    big = "x" * 500
    capped = _cap_tool_result("get_entity_states", big)
    assert len(capped) < 300 and capped.startswith("x" * 100)
    # File-content tools are never truncated: a cut read could be written back.
    assert _cap_tool_result("get_automation", big) == big
    assert _cap_tool_result("search_config_files", big) == big


def test_reasoning_effort_sent_only_when_set(agent, monkeypatch):
    fake, _, _ = _run(agent, [_final()])
    assert "reasoning" not in (fake.requests[0].get("extra_body") or {})
    monkeypatch.setenv("REASONING_EFFORT", "High")
    fake, _, _ = _run(agent, [_final()])
    assert fake.requests[0]["extra_body"]["reasoning"] == {"effort": "high"}
    monkeypatch.setenv("REASONING_EFFORT", "turbo")
    fake, _, _ = _run(agent, [_final()])
    assert "reasoning" not in fake.requests[0]["extra_body"]


def test_fast_model_slot(monkeypatch):
    """Main model runs the whole loop; FAST_MODEL only feeds side tasks, same client."""
    for k, v in {"OPENAI_API_KEY": "t", "OPENAI_API_URL": "https://openrouter.ai/api/v1",
                 "OPENAI_MODEL": "z-ai/glm-5.3-flash", "FAST_MODEL": "openai/gpt-6-luna"}.items():
        monkeypatch.setenv(k, v)
    for k in ("RESEARCH_API_URL", "RESEARCH_API_KEY", "SUGGESTION_API_URL", "SUGGESTION_API_KEY"):
        monkeypatch.delenv(k, raising=False)

    async def build():
        return AgentSystem(MagicMock())

    a = asyncio.run(build())
    assert a.config_model == "z-ai/glm-5.3-flash" and a.config_client is a.client
    assert a._fast_client_and_model() == (a.client, "openai/gpt-6-luna")

def test_tool_schemas_match_tool_functions(agent):
    """Every schema argument must exist on the Python tool, or validated calls crash."""
    import inspect
    fake, _, _ = _run(agent, [_final()])
    holder = {}

    async def build():
        holder["a"] = agent()
    asyncio.run(build())
    tools_obj = holder["a"].tools
    bad = []
    for t in fake.requests[0]["tools"]:
        fn = t["function"]
        method = getattr(tools_obj, fn["name"], None)
        if method is None:
            bad.append(f"{fn['name']}: no AgentTools method")
            continue
        sig = inspect.signature(method)
        if any(p.kind == p.VAR_KEYWORD for p in sig.parameters.values()):
            continue
        for arg in (fn.get("parameters") or {}).get("properties") or {}:
            if arg not in sig.parameters:
                bad.append(f"{fn['name']}.{arg}")
    assert not bad, bad


def test_validate_tool_args_coerces_and_reports():
    from src.agents.agent_system import _validate_tool_args
    schema = {"type": "object", "required": ["path"], "properties": {
        "path": {"type": "string"}, "limit": {"type": "integer"}, "force": {"type": "boolean"},
        "items": {"type": "array"}, "mode": {"type": "string", "enum": ["a", "b"]}}}
    args, err = _validate_tool_args("t", {"path": "x", "limit": "5", "force": "true", "items": "[1]"}, schema)
    assert err is None and args == {"path": "x", "limit": 5, "force": True, "items": [1]}
    _, err = _validate_tool_args("t", {"limit": "many", "colour": 1, "mode": "c"}, schema)
    assert "missing required path" in err and "unknown argument(s) colour" in err
    assert "limit expected integer" in err and "mode must be one of" in err
    assert _validate_tool_args("t", {"x": 1}, None) == ({"x": 1}, None)


def test_invalid_tool_args_are_rejected_before_dispatch(agent):
    fake, events, kinds = _run(agent, [
        _call("patch_config_key", {"file_path": "automations.yaml", "bogus": 1}),
        _final("Fixed."),
    ])
    assert kinds[-1] == "complete", events
    sent = json.dumps(fake.requests[1]["messages"])
    assert "Invalid arguments for patch_config_key" in sent and "unknown argument(s) bogus" in sent

def test_required_null_argument_is_present():
    from src.agents.agent_system import _validate_tool_args
    schema = {"type": "object", "required": ["new_value"], "properties": {"new_value": {}}}
    assert _validate_tool_args("t", {"new_value": None}, schema) == ({"new_value": None}, None)


def test_turn_outcome_recorded_once_per_turn(agent):
    um = MagicMock()
    _, _, kinds = _run(agent, [_final()], attrs={"usage_manager": um})
    assert kinds[-1] == "complete"
    assert um.record_turn.call_count == 1 and um.record_turn.call_args.kwargs["ok"] is True
    assert um.record_turn.call_args.kwargs["model"] == "openai/gpt-6.1-sol"

    um = MagicMock()
    _, _, kinds = _run(agent, [], attrs={"usage_manager": um})  # client fails: no scripted reply
    assert "error" in kinds
    assert um.record_turn.call_count == 1 and um.record_turn.call_args.kwargs["ok"] is False


def test_router_slug_records_served_model(agent):
    um = MagicMock()
    routed = [NS(choices=c.choices, usage=c.usage, model="z-ai/glm-5.3-flash") for c in _final()]
    _, _, kinds = _run(agent, [routed], attrs={"usage_manager": um})
    assert kinds[-1] == "complete"
    assert um.record.call_args.kwargs["model"] == "z-ai/glm-5.3-flash"
    assert um.record_turn.call_args.kwargs["model"] == "z-ai/glm-5.3-flash"

IMG = "data:image/jpeg;base64,QUJD"


def _run_images(make, script, images):
    fake = FakeClient(script)

    async def go():
        a = make()
        a.client = a.suggestion_client = a.config_client = fake
        return [e async for e in a.chat_stream("what is this?", [], session_id="sess-1", images=images)]
    return fake, asyncio.run(go())


def test_images_sent_as_content_parts(agent):
    fake, events = _run_images(agent, [_final("A dashboard.")], [IMG])
    assert events[-1]["event"] == "complete", events
    user = [m for m in fake.requests[0]["messages"] if m.get("role") == "user"][-1]
    assert user["content"][0]["type"] == "text" and "what is this?" in user["content"][0]["text"]
    assert user["content"][1] == {"type": "image_url", "image_url": {"url": IMG}}


def test_provider_image_rejection_gets_clear_error(agent):
    class Rejecting(FakeClient):
        async def _create(self, **params):
            raise Exception("No endpoints found that support image input")
    fake = Rejecting([])

    async def go():
        a = agent()
        a.client = a.suggestion_client = a.config_client = fake
        return [e async for e in a.chat_stream("x", [], session_id="s", images=[IMG])]
    events = asyncio.run(go())
    err = json.loads(events[-1]["data"])["error"]
    assert events[-1]["event"] == "error" and "does not accept images" in err


def test_image_turn_never_routes_to_fast_model(agent, monkeypatch):
    monkeypatch.setenv("COMPLEXITY_ROUTING", "on")
    main, cheap = FakeClient([_final("A dashboard.")]), FakeClient([_final("cheap")])

    async def go():
        a = agent()
        a.client = a.config_client = main
        a.suggestion_client, a.suggestion_model = cheap, "cheap/model"
        return [e async for e in a.chat_stream("what is this?", [], session_id="s", images=[IMG])]
    asyncio.run(go())
    assert main.requests and not cheap.requests


def test_gemini_write_intent_with_image_binds_tools_on_iter1(agent, monkeypatch):
    monkeypatch.setenv("OPENAI_MODEL", "google/gemini-4-neon")
    fake = FakeClient([
        _call("patch_config_block", {"file_path": "automations.yaml", "anchor": "automations[alias=morning LIGHT]",
                                     "new_block": "id: '1'\nalias: Morning light\ntrigger: []\naction: []\n"}),
        _final("Updated."),
    ])

    async def go():
        a = agent()
        a.client = a.suggestion_client = a.config_client = fake
        return [e async for e in a.chat_stream(
            "Based on screenshot can you update my gas prices?", [], session_id="sess-gem", images=[IMG]
        )]
    events = asyncio.run(go())
    assert fake.requests[0]["tool_choice"] == "auto" and fake.requests[0].get("tools")
    assert len(fake.requests) == 2
    assert events[-1]["event"] == "complete"


def test_history_images_rehydrated_and_capped(agent, tmp_path):
    from src.conversations.manager import ConversationManager
    cm = ConversationManager(sessions_dir=str(tmp_path))
    img1 = "data:image/png;base64,iVBORw0KGgo="
    img2 = "data:image/jpeg;base64,/9j/4AAQ"
    img3 = "data:image/webp;base64,UklGRg=="
    id1 = cm.save_images("sess-1", [img1])[0]
    id23 = cm.save_images("sess-1", [img2, img3])

    fake = FakeClient([_final("Got it.")])
    history = [
        {"role": "user", "content": "turn 1", "image_ids": [id1]},
        {"role": "assistant", "content": "answer 1"},
        {"role": "user", "content": "turn 2", "image_ids": id23},
        {"role": "assistant", "content": "answer 2"},
    ]

    async def go():
        a = agent(conversation_manager=cm)
        a.client = a.suggestion_client = a.config_client = fake
        return [e async for e in a.chat_stream("follow up", history, session_id="sess-1", images=[IMG])]

    events = asyncio.run(go())
    assert events[-1]["event"] == "complete"
    sent_msgs = fake.requests[0]["messages"]
    # image_ids must be stripped from every message sent to the provider
    assert all("image_ids" not in m for m in sent_msgs)
    # Current turn has 1 image, so history budget = 2 (turn 2's 2 images; turn 1's image skipped)
    u1, u2, u3 = [m for m in sent_msgs if m.get("role") == "user"]
    assert isinstance(u1["content"], str)
    assert isinstance(u2["content"], list) and len(u2["content"]) == 3
    assert u2["content"][1]["image_url"]["url"] == img2
    assert u2["content"][2]["image_url"]["url"] == img3
    assert isinstance(u3["content"], list) and u3["content"][1]["image_url"]["url"] == IMG


def test_history_invalid_image_ids_degrade_cleanly_and_skip_cheap_routing(agent, monkeypatch, tmp_path):
    from src.conversations.manager import ConversationManager
    monkeypatch.setenv("COMPLEXITY_ROUTING", "on")
    cm = ConversationManager(sessions_dir=str(tmp_path))
    valid_id = cm.save_images("sess-1", [IMG])[0]
    main, cheap = FakeClient([_final("main")]), FakeClient([_final("cheap")])
    history = [
        {"role": "user", "content": "look", "image_ids": ["../bad.png", valid_id]},
        {"role": "assistant", "content": "ok"},
    ]

    async def go():
        a = agent(conversation_manager=cm)
        a.client = a.config_client = main
        a.suggestion_client, a.suggestion_model = cheap, "cheap/model"
        return [e async for e in a.chat_stream("what else?", history, session_id="sess-1")]

    events = asyncio.run(go())
    assert events[-1]["event"] == "complete"
    assert main.requests and not cheap.requests
    u1 = [m for m in main.requests[0]["messages"] if m.get("role") == "user"][0]
    assert len(u1["content"]) == 2 and u1["content"][1]["image_url"]["url"] == IMG


def test_blockify_cache_control_handles_multimodal_list():
    msgs = [
        {
            "role": "user",
            "content": [{"type": "text", "text": "hi"}, {"type": "image_url", "image_url": {"url": IMG}}],
            "cache_control": {"type": "ephemeral"},
        }
    ]
    out = AgentSystem._blockify_cache_control(msgs)
    assert "cache_control" not in out[0]
    assert out[0]["content"][-1]["cache_control"] == {"type": "ephemeral"}


# --- generate_suggestions: bounded read-only tool loop -------------------------

class _JsonClient:
    """Non-streaming fake: each create() pops (content, tool_calls)."""

    def __init__(self, replies):
        self.replies, self.requests = list(replies), []
        self.base_url = "https://openrouter.ai/api/v1"
        self.chat = NS(completions=NS(create=self._create))

    async def _create(self, **params):
        self.requests.append(params)
        content, calls, *extra = self.replies.pop(0)
        usage = NS(prompt_tokens=50, completion_tokens=5, total_tokens=55, prompt_tokens_details=None)
        return NS(choices=[NS(message=NS(content=content, tool_calls=calls, model_extra=(extra or [None])[0]), finish_reason="stop")], usage=usage)


def _tc(name, args, cid):
    raw = args if isinstance(args, str) else json.dumps(args)
    return NS(id=cid, type="function", function=NS(name=name, arguments=raw))


SUGG_JSON = json.dumps({"suggestions": [
    {"title": "Desk lamp at dusk", "type": "new", "entities": ["light.desk"]},
    {"title": "Old idea", "type": "new"},
]})


def _suggest(make, replies, monkeypatch, tmp_path, model=None):
    monkeypatch.setenv("HA_CONFIG_DIR", str(tmp_path))
    (tmp_path / ".ai_agent_suggestions_dismissed.json").write_text('["Old idea"]', encoding="utf-8")
    fake, calls = _JsonClient(replies), []

    async def go():
        a = make()
        a.client = a.suggestion_client = fake
        if model:
            a.suggestion_model = model

        async def states():
            return [{"entity_id": "light.desk", "attributes": {"friendly_name": "Desk"}},
                    {"entity_id": "sensor.desk_temp", "attributes": {"friendly_name": "Desk temp", "device_class": "temperature"}}]

        async def empty():
            return []

        async def search_entities(**kw):
            calls.append(("search_entities", kw))
            return {"success": True, "entities": '"Desk"[light.desk]=off'}

        async def propose_config_changes(**kw):
            calls.append(("propose_config_changes", kw))
            return {"success": True}

        a.tools._all_states = states
        a.tools._get_all_entities = a.tools._get_all_devices = a.tools._get_all_areas = empty
        a.tools.search_entities = search_entities
        a.tools.propose_config_changes = propose_config_changes
        events = []

        async def cb(e):
            events.append(e)

        return await a.generate_suggestions(resource_types=["entity_states"], progress_cb=cb), events

    result, events = asyncio.run(go())
    return fake, result, events, calls


def _tool_names(request):
    return {t["function"]["name"] for t in request.get("tools", [])}


def test_suggestions_tool_loop_blocks_writes_survives_bad_args_and_filters_dismissed(agent, monkeypatch, tmp_path):
    fake, result, events, calls = _suggest(agent, [
        (None, [_tc("search_entities", {"query": "desk"}, "c1")], {"reasoning_details": [{"type": "reasoning.encrypted", "data": "x"}]}),
        (None, [_tc("propose_config_changes", {"changes": []}, "c2"),
                _tc("search_entities", '{"query": "a"b"}', "c3")]),
        (SUGG_JSON, None),
    ], monkeypatch, tmp_path)

    assert result["success"], result
    assert [s["title"] for s in result["suggestions"]] == ["Desk lamp at dusk"]
    assert calls == [("search_entities", {"query": "desk"})]
    assert "propose_config_changes" not in _tool_names(fake.requests[0])
    assert {"search_entities", "get_entity_states", "list_automations"} <= _tool_names(fake.requests[0])
    tool_msgs = {m["tool_call_id"]: m["content"] for m in fake.requests[2]["messages"] if m.get("role") == "tool"}
    assert '"blocked": true' in tool_msgs["c2"]
    assert "invalid" in tool_msgs["c3"].lower()
    assert "[light.desk]=off" in tool_msgs["c1"]
    assert any("search_entities" in str(e.get("message", "")) for e in events)
    replayed = [m for m in fake.requests[1]["messages"] if m.get("role") == "assistant"]
    assert replayed[0]["reasoning_details"] == [{"type": "reasoning.encrypted", "data": "x"}]
    assert "sensor.desk_temp" not in fake.requests[0]["messages"][1]["content"]


def test_suggestions_tool_loop_forces_answer_after_round_cap(agent, monkeypatch, tmp_path):
    monkeypatch.setenv("SUGGESTION_MAX_TOOL_ROUNDS", "1")
    fake, result, _, _ = _suggest(agent, [
        (None, [_tc("search_entities", {"query": "desk"}, "c1")]),
        (SUGG_JSON, None),
    ], monkeypatch, tmp_path)

    assert result["success"], result
    assert fake.requests[0]["tool_choice"] == "auto"
    assert fake.requests[1]["tool_choice"] == "none"


def test_suggestions_fall_back_to_single_shot_when_loop_returns_no_json(agent, monkeypatch, tmp_path):
    fake, result, _, _ = _suggest(agent, [
        ("I would suggest a few things, but let me think.", None),
        (SUGG_JSON, None),
    ], monkeypatch, tmp_path)

    assert result["success"], result
    assert len(fake.requests) == 2
    assert "tools" in fake.requests[0] and "tools" not in fake.requests[1]
    assert "[sensor.desk_temp]" in fake.requests[1]["messages"][1]["content"]


@pytest.mark.parametrize("env,model", [({"SUGGESTION_MODE": "single"}, None), ({}, "google/gemini-2.5-flash")])
def test_suggestions_single_shot_for_single_mode_and_text_first_models(agent, monkeypatch, tmp_path, env, model):
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    fake, result, _, _ = _suggest(agent, [(SUGG_JSON, None)], monkeypatch, tmp_path, model=model)

    assert result["success"], result
    assert len(fake.requests) == 1 and "tools" not in fake.requests[0]
    assert "[sensor.desk_temp]" in fake.requests[0]["messages"][1]["content"]
