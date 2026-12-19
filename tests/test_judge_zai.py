"""The judge on Z.AI's own API: request shape, refusal of another model, and stopping on errors. No network."""
import importlib.util
import io
import json
import urllib.error
import urllib.request
from pathlib import Path

import dotenv
import pandas as pd
import pytest

REPO = Path(__file__).resolve().parents[1]
CELL = {"paper_id": "P1", "field_id": "rai:dataBiases", "system_id": "leaderboard_test",
        "gold_value": "Skewed toward English sources.", "candidate": "Mostly English text."}


def _load(name, rel):
    spec = importlib.util.spec_from_file_location(name, REPO / rel)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def evaluate(monkeypatch):
    monkeypatch.setattr(dotenv, "load_dotenv", lambda *a, **k: False)     # never read a real .env in tests
    monkeypatch.setattr(dotenv, "find_dotenv", lambda *a, **k: "")
    monkeypatch.setenv("ZAI_API_KEY", "test-zai-key")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-openrouter-key")
    monkeypatch.setattr("time.sleep", lambda s: None)
    return _load("evaluate_system", "scripts/evaluate_system.py")


def _reply(model, score=1, provider=None):
    body = {"model": model, "choices": [{"message": {"content": json.dumps({"score": score, "reason": "ok"})}}],
            "usage": {"prompt_tokens": 530, "completion_tokens": 40}}
    if provider:
        body["provider"] = provider
    return io.BytesIO(json.dumps(body).encode())


def _fake_urlopen(monkeypatch, answer):
    sent = []

    def urlopen(req, timeout=None):
        sent.append(req)
        return answer(req)

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)
    return sent


def test_zai_request_has_the_judge_prompt_model_and_no_thinking(evaluate, monkeypatch):
    sent = _fake_urlopen(monkeypatch, lambda req: _reply("glm-5", score=2))
    judge = evaluate.load_judge("zai")
    row = judge.process_cell_v2min(CELL)

    assert row["score"] == 2 and row["input_tokens"] == 530
    assert len(sent) == 1
    req = sent[0]
    assert req.full_url == "https://api.z.ai/api/paas/v4/chat/completions"
    assert req.get_header("Authorization") == "Bearer test-zai-key"
    body = json.loads(req.data)
    assert body["model"] == "glm-5"
    assert body["thinking"] == {"type": "disabled"}
    assert body["temperature"] == 0.0 and body["max_tokens"] == 4000
    assert "response_format" not in body and "max_completion_tokens" not in body
    assert "provider" not in body and "reasoning" not in body
    assert body["messages"] == [
        {"role": "system", "content": judge.SYSTEM},
        {"role": "user", "content": judge.v2min_user(CELL["field_id"], CELL["gold_value"], CELL["candidate"])},
    ]


def test_openrouter_request_is_unchanged(evaluate, monkeypatch):
    sent = _fake_urlopen(monkeypatch, lambda req: _reply("z-ai/glm-5", provider="Z.AI"))
    row = evaluate.load_judge("openrouter").process_cell_v2min(CELL)

    assert row["score"] == 1
    req = sent[0]
    assert req.full_url == "https://openrouter.ai/api/v1/chat/completions"
    assert req.get_header("Authorization") == "Bearer test-openrouter-key"
    body = json.loads(req.data)
    assert body["model"] == "z-ai/glm-5" and body["reasoning"] == {"effort": "none"}
    assert body["provider"] == {"order": ["z-ai"], "allow_fallbacks": False}
    assert body["max_completion_tokens"] == 4000 and "response_format" not in body


def test_a_reply_from_another_model_is_refused(evaluate, monkeypatch, tmp_path):
    sent = _fake_urlopen(monkeypatch, lambda req: _reply("glm-5.2"))
    row = evaluate.load_judge("zai").process_cell_v2min(CELL)
    assert row["score"] is None and "not glm-5" in row["reason"]
    assert len(sent) == 3                                    # the judge module's 3 tries, then it gives up

    with pytest.raises(SystemExit) as stop:
        evaluate.judge_answers([CELL], tmp_path / "verdicts.parquet", workers=1, provider="zai")
    assert "not glm-5" in str(stop.value)


def test_the_run_stops_at_the_first_failed_answer(evaluate, monkeypatch, tmp_path):
    cells = [{**CELL, "paper_id": p} for p in ["P1", "P2", "P3", "P4"]]

    def answer(req):
        if b"Bad answer" in req.data:
            raise urllib.error.HTTPError(req.full_url, 429, "Too Many Requests", {}, None)
        return _reply("glm-5")

    cells[1]["candidate"] = "Bad answer"
    sent = _fake_urlopen(monkeypatch, answer)
    cache = tmp_path / "verdicts.parquet"
    with pytest.raises(SystemExit) as stop:
        evaluate.judge_answers(cells, cache, workers=1, provider="zai")

    message = str(stop.value)
    assert "failed on P2" in message and "429" in message and "Nothing was scored" in message
    assert "test-zai-key" not in message
    saved = pd.read_parquet(cache)
    assert "P1" in set(saved.paper_id) and "P2" not in set(saved.paper_id)
    assert saved.score.notna().all() and not saved.reason.str.startswith("ERROR").any()
    assert sum(b"Bad answer" in r.data for r in sent) == 3
    assert len(sent) < 3 + 4                                 # the rest were not all sent
