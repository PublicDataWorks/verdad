"""Stage 3 prompt cache: one explicit Gemini cache shared by every Stage 3 run (VER-493)."""

from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from google.genai.types import FunctionDeclaration, Tool

from processing_pipeline.constants import GeminiModel
from processing_pipeline.stage_3 import prompt_cache

TOOLS = [Tool(function_declarations=[FunctionDeclaration(name="searxng_web_search")])]
OTHER_TOOLS = [Tool(function_declarations=[FunctionDeclaration(name="web_url_read")])]


@pytest.fixture(autouse=True)
def clock(monkeypatch):
    monkeypatch.setattr(prompt_cache, "_CACHES", {})
    now = [1000.0]
    monkeypatch.setattr(prompt_cache.time, "monotonic", lambda: now[0])
    return now


def fake_client(*live):
    client = Mock()
    client.caches.list.return_value = [SimpleNamespace(name=name, display_name=shown) for name, shown in live]
    client.caches.create.return_value = SimpleNamespace(name="cachedContents/new")
    return client


def shared(client, model=GeminiModel.GEMINI_3_8_FLASH, system="be careful", fixed="the fixed prompt", tools=TOOLS):
    return prompt_cache.shared_cache(client, model, system, fixed, tools)


def created(client):
    return client.caches.create.call_args.kwargs["config"]


def another_process(monkeypatch):
    monkeypatch.setattr(prompt_cache, "_CACHES", {})


def test_first_use_creates_a_cache_of_tools_system_instruction_and_fixed_prompt():
    client = fake_client()

    assert shared(client) == "cachedContents/new"

    assert client.caches.create.call_args.kwargs["model"] == GeminiModel.GEMINI_3_8_FLASH
    config = created(client)
    assert config.system_instruction == "be careful"
    assert [(content.role, content.parts[0].text) for content in config.contents] == [("user", "the fixed prompt")]
    assert config.tools == TOOLS
    assert config.ttl == "3600s"


def test_the_cache_is_reused_without_an_api_call_until_renewal(clock):
    client = fake_client()
    shared(client)
    clock[0] += prompt_cache.RENEW_AFTER_S - 1

    assert shared(client) == "cachedContents/new"

    assert client.caches.list.call_count == 1
    assert client.caches.create.call_count == 1
    client.caches.update.assert_not_called()


def test_another_process_finds_the_live_cache_instead_of_creating_one(monkeypatch):
    first = fake_client()
    shared(first)
    another_process(monkeypatch)
    second = fake_client(("cachedContents/other", "detection"), ("cachedContents/new", created(first).display_name))

    assert shared(second) == "cachedContents/new"

    second.caches.create.assert_not_called()
    assert second.caches.update.call_args.kwargs["name"] == "cachedContents/new"
    assert second.caches.update.call_args.kwargs["config"].ttl == "3600s"


def test_renewal_extends_the_live_cache(clock):
    client = fake_client()
    shared(client)
    client.caches.list.return_value = [
        SimpleNamespace(name="cachedContents/new", display_name=created(client).display_name)
    ]
    clock[0] += prompt_cache.RENEW_AFTER_S

    assert shared(client) == "cachedContents/new"

    assert client.caches.create.call_count == 1
    assert client.caches.update.call_args.kwargs["config"].ttl == "3600s"


def test_an_expired_cache_is_created_again_at_renewal(clock):
    client = fake_client()
    shared(client)
    clock[0] += prompt_cache.RENEW_AFTER_S

    shared(client)

    assert client.caches.create.call_count == 2


def test_processes_that_created_two_caches_settle_on_one(monkeypatch):
    client = fake_client()
    shared(client)
    name = created(client).display_name
    another_process(monkeypatch)

    assert shared(fake_client(("cachedContents/b", name), ("cachedContents/a", name))) == "cachedContents/a"
    another_process(monkeypatch)
    assert shared(fake_client(("cachedContents/a", name), ("cachedContents/b", name))) == "cachedContents/a"


@pytest.mark.parametrize(
    "changed",
    [{"model": GeminiModel.GEMINI_3_5_FLASH}, {"system": "be bold"}, {"fixed": "a new prompt"}, {"tools": OTHER_TOOLS}],
)
def test_a_change_of_model_prompt_or_tools_gets_its_own_cache(changed):
    client = fake_client()
    shared(client)
    name = created(client).display_name
    client.caches.list.return_value = [SimpleNamespace(name="cachedContents/new", display_name=name)]

    shared(client, **changed)

    assert client.caches.create.call_count == 2
    assert created(client).display_name != name


def test_a_failed_look_up_runs_uncached_until_the_next_renewal(clock):
    client = fake_client()
    client.caches.list.side_effect = RuntimeError("boom")

    assert shared(client) is None
    assert shared(client) is None
    assert client.caches.list.call_count == 1

    client.caches.list.side_effect = None
    clock[0] += prompt_cache.RENEW_AFTER_S
    assert shared(client) == "cachedContents/new"


def test_a_forgotten_cache_is_not_used_until_the_next_renewal(clock):
    client = fake_client()
    shared(client)

    prompt_cache.forget("cachedContents/new")

    assert shared(client) is None
    assert client.caches.list.call_count == 1
    clock[0] += prompt_cache.RENEW_AFTER_S
    assert shared(client) == "cachedContents/new"
