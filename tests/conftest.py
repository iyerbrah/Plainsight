"""Run every test from the project folder, where the app expects its files."""
import os
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

# Fixed settings, set before the app loads, so a local .env can't change what the tests see.
# The key is a dummy: tests never call OpenAI, and this makes sure they can't use a real key.
os.environ.update({
    "LLM_PROVIDER": "openai",
    "OPENAI_API_KEY": "test-key-not-real",
    "OPENAI_MODEL": "gpt-5.4-mini",
    "REASONING_EFFORT": "low",
    "RATE_LIMIT_PER_HOUR": "20",
    "DAILY_QUESTION_CAP": "300",
    "DAILY_SPEND_CAP_USD": "2",
    "PLAINSIGHT_MODEL": "deepseek/deepseek-v4-flash",
    "OPENROUTER_API_KEY": "test-key-not-real",
    # The store and uploads go to a throwaway folder, never the project's state/.
    "PLAINSIGHT_STATE_DIR": tempfile.mkdtemp(prefix="plainsight-test-"),
})


class FakeClient:
    """Stands in for the OpenAI client: replies with the given texts in order, and records the prompts."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.prompts = []
        self.calls = []
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        self.calls.append(kwargs)
        self.prompts.append(kwargs["messages"][-1]["content"])
        message = SimpleNamespace(content=self.replies.pop(0))
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=None)


@pytest.fixture
def fake_client():
    return FakeClient


class ScriptedClient:
    """Stands in for a tool-calling model. Each reply is a list of (tool, args) calls, or a plain string.

    Records every request, so tests can check what the agent sent.
    """

    def __init__(self, *replies, cost=None):
        from openai.types.chat import ChatCompletionMessage

        self._message = ChatCompletionMessage
        self.replies = list(replies)
        self.requests = []
        self.cost = cost
        self.chat = SimpleNamespace(completions=SimpleNamespace(create=self._create))

    def _create(self, **kwargs):
        import json

        self.requests.append(kwargs | {"messages": list(kwargs["messages"])})
        reply = self.replies.pop(0)
        if isinstance(reply, str):
            message = self._message(role="assistant", content=reply)
        else:
            calls = [{"id": f"call_{len(self.requests)}_{i}", "type": "function",
                      "function": {"name": name, "arguments": args if isinstance(args, str) else json.dumps(args)}}
                     for i, (name, args) in enumerate(reply)]
            message = self._message(role="assistant", content=None, tool_calls=calls)
        usage = SimpleNamespace(prompt_tokens=1000, completion_tokens=100,
                                prompt_tokens_details=SimpleNamespace(cached_tokens=400), cost=self.cost,
                                model_extra={})
        return SimpleNamespace(choices=[SimpleNamespace(message=message)], usage=usage)


@pytest.fixture
def scripted():
    return ScriptedClient


@pytest.fixture
def tmp_state(tmp_path, monkeypatch):
    """A fresh state folder (SQLite store, uploads) for each test."""
    monkeypatch.setenv("PLAINSIGHT_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"
