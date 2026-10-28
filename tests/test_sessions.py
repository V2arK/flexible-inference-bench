import asyncio
import json
import os
import random
import subprocess
import sys
import threading

import numpy as np
import pytest
from aiohttp import web
from transformers import AutoTokenizer

import flexible_inference_benchmark.engine.backend_functions as backend_functions
import flexible_inference_benchmark.engine.data as data
from flexible_inference_benchmark.engine.backend_functions import (
    RequestFuncInput,
    RequestFuncOutput,
    async_request_openai_chat_completions,
)
from flexible_inference_benchmark.engine.client import Client
from sharegpt_data import SHAREGPT_DATA


@pytest.fixture(scope="module")
def tokenizer():
    return AutoTokenizer.from_pretrained("gpt2")


@pytest.fixture
def sharegpt_file(tmp_path):
    path = tmp_path / "sharegpt.json"
    path.write_text(json.dumps(SHAREGPT_DATA))
    return str(path)


def _human_gpt_pairs(conversation):
    messages = conversation["conversations"]
    start = next(i for i, m in enumerate(messages) if m["from"] == "human")
    pairs = []
    for i in range(start, len(messages) - 1, 2):
        if messages[i]["from"] != "human" or messages[i + 1]["from"] != "gpt":
            break
        pairs.append((messages[i]["value"], messages[i + 1]["value"]))
    return pairs


def test_sessions_replay_each_conversation_turn_by_turn(sharegpt_file, tokenizer):
    random.seed(0)
    sessions = data.ShareGPTSessions(sharegpt_file, tokenizer).generate_sessions(20)

    assert len(sessions) == 20
    assert len({s.session_id for s in sessions}) == 20
    by_id = {c["id"]: c for c in SHAREGPT_DATA}
    for session in sessions:
        pairs = _human_gpt_pairs(by_id[session.conversation_id])
        assert [(t.user, t.assistant) for t in session.turns] == pairs
        for turn in session.turns:
            assert turn.user_len == len(tokenizer.encode(turn.user))
            assert turn.output_len == len(tokenizer.encode(turn.assistant))


def test_session_history_carries_the_recorded_assistant_replies(sharegpt_file, tokenizer):
    random.seed(0)
    sessions = data.ShareGPTSessions(sharegpt_file, tokenizer).generate_sessions(100)
    session = next(s for s in sessions if len(s.turns) >= 3)

    assert session.history(0) == []
    assert session.history(2) == [
        {"role": "user", "content": session.turns[0].user},
        {"role": "assistant", "content": session.turns[0].assistant},
        {"role": "user", "content": session.turns[1].user},
        {"role": "assistant", "content": session.turns[1].assistant},
    ]
    expected = sum(t.user_len + t.output_len for t in session.turns[:2]) + session.turns[2].user_len
    assert session.prompt_len(2) == expected


def test_sessions_cap_turns_context_and_output(sharegpt_file, tokenizer):
    random.seed(0)
    sessions = data.ShareGPTSessions(
        sharegpt_file, tokenizer, max_turns=2, max_context_tokens=1500, max_output_tokens=64
    ).generate_sessions(100)

    assert sessions
    for session in sessions:
        assert 1 <= len(session.turns) <= 2
        for i, turn in enumerate(session.turns):
            assert 1 <= turn.output_len <= 64
            assert session.prompt_len(i) + turn.output_len <= 1500


def test_sessions_share_a_system_prompt_within_a_group(sharegpt_file, tokenizer):
    random.seed(0)
    np.random.seed(0)
    system_prompts = data.generate_system_prompts(tokenizer, num_groups=3, num_tokens=200)
    sessions = data.ShareGPTSessions(sharegpt_file, tokenizer, system_prompts=system_prompts).generate_sessions(9)

    assert len(set(system_prompts)) == 3
    # Groups must diverge at their first tokens, or they would share a cached prefix.
    assert len({tuple(tokenizer.encode(p)[:4]) for p in system_prompts}) == 3
    for prompt in system_prompts:
        assert abs(len(tokenizer.encode(prompt)) - 200) <= 20
    for i, session in enumerate(sessions):
        assert session.system_prompt == system_prompts[i % 3]
        assert session.history(0) == [{"role": "system", "content": system_prompts[i % 3]}]
        assert session.prompt_len(0) == session.system_prompt_len + session.turns[0].user_len


def _client(max_concurrent=None):
    return Client(
        "openai-chat",
        "http://127.0.0.1:1/v1/chat/completions",
        "http://127.0.0.1:1",
        "model",
        1,
        False,
        True,
        False,
        True,
        True,
        {},
        False,
        max_concurrent,
        None,
        None,
    )


def test_client_sends_session_turns_in_order_with_the_session_header(sharegpt_file, tokenizer, monkeypatch):
    random.seed(0)
    sessions = data.ShareGPTSessions(sharegpt_file, tokenizer, max_turns=4).generate_sessions(6)
    in_flight = {}
    max_in_flight = 0
    seen = []

    async def fake_request(idx, request_func_input, pbar, verbose, wait_time):
        nonlocal max_in_flight
        session_id = request_func_input.extra_headers["X-Session-Id"]
        assert not in_flight.get(session_id), "two turns of one session overlapped"
        in_flight[session_id] = True
        max_in_flight = max(max_in_flight, sum(in_flight.values()))
        seen.append((session_id, len(request_func_input.history), request_func_input.prompt))
        await asyncio.sleep(0.01)
        in_flight[session_id] = False
        return RequestFuncOutput(success=True, prompt_len=request_func_input.prompt_len)

    monkeypatch.setitem(backend_functions.ASYNC_REQUEST_FUNCS, "openai-chat", fake_request)
    client = _client(max_concurrent=2)
    inputs, outputs = asyncio.run(
        client.benchmark_sessions(sessions, [0.0] * len(sessions), "X-Session-Id", ["x-smg-routed-worker-id"], 0.0)
    )

    assert max_in_flight <= 2
    assert len(outputs) == len(inputs) == sum(len(s.turns) for s in sessions)
    for session in sessions:
        sent = [(h, p) for sid, h, p in seen if sid == session.session_id]
        assert sent == [(len(session.history(i)), t.user) for i, t in enumerate(session.turns)]
    for (prompt, prompt_len, output_len), output in zip(inputs, outputs):
        session = next(s for s in sessions if s.session_id == output.session_id)
        assert prompt == session.turns[output.turn].user
        assert prompt_len == session.prompt_len(output.turn)
        assert output_len == session.turns[output.turn].output_len


@pytest.mark.parametrize("replay_generated", [True, False])
def test_client_replays_generated_or_recorded_replies_as_history(
    sharegpt_file, tokenizer, monkeypatch, replay_generated
):
    random.seed(0)
    sessions = data.ShareGPTSessions(sharegpt_file, tokenizer, max_turns=3).generate_sessions(100)
    session = next(s for s in sessions if len(s.turns) == 3)
    histories = []

    async def fake_request(idx, request_func_input, pbar, verbose, wait_time):
        turn = len(request_func_input.history) // 2
        histories.append(request_func_input.history)
        # The second turn fails, so the third turn falls back to the recorded reply.
        return RequestFuncOutput(success=turn != 1, generated_text=f"generated reply {turn}")

    monkeypatch.setitem(backend_functions.ASYNC_REQUEST_FUNCS, "openai-chat", fake_request)
    asyncio.run(_client().benchmark_sessions([session], [0.0], None, [], 0.0, replay_generated=replay_generated))

    replies = [m["content"] for m in histories[2] if m["role"] == "assistant"]
    if replay_generated:
        assert replies == ["generated reply 0", session.turns[1].assistant]
    else:
        assert replies == [session.turns[0].assistant, session.turns[1].assistant]


def test_client_omits_the_session_header_when_none_is_named(sharegpt_file, tokenizer, monkeypatch):
    random.seed(0)
    sessions = data.ShareGPTSessions(sharegpt_file, tokenizer, max_turns=1).generate_sessions(2)
    headers = []

    async def fake_request(idx, request_func_input, pbar, verbose, wait_time):
        headers.append(request_func_input.extra_headers)
        return RequestFuncOutput(success=True)

    monkeypatch.setitem(backend_functions.ASYNC_REQUEST_FUNCS, "openai-chat", fake_request)
    asyncio.run(_client().benchmark_sessions(sessions, [0.0, 0.0], None, [], 0.0))

    assert headers == [{}, {}]


def test_chat_request_sends_history_and_headers_and_records_cache_usage():
    received = {}

    async def handler(request):
        received["headers"] = dict(request.headers)
        received["body"] = await request.json()
        response = web.StreamResponse(headers={"x-smg-routed-worker-id": "worker-2"})
        await response.prepare(request)
        chunks = [
            {"choices": [{"delta": {"content": "Hi"}}]},
            {"choices": [{"delta": {"content": " there"}}]},
            {
                "choices": [],
                "usage": {
                    "prompt_tokens": 120,
                    "completion_tokens": 2,
                    "prompt_tokens_details": {"cached_tokens": 96},
                },
            },
        ]
        for chunk in chunks:
            await response.write(f"data: {json.dumps(chunk)}\n\n".encode())
        await response.write(b"data: [DONE]\n\n")
        return response

    async def run():
        app = web.Application()
        app.router.add_post("/v1/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            request = RequestFuncInput(
                prompt="And now?",
                media=[],
                api_url=f"http://127.0.0.1:{port}/v1/chat/completions",
                prompt_len=10,
                output_len=2,
                model="model",
                cookies={},
                ssl=False,
                history=[{"role": "user", "content": "Hello"}, {"role": "assistant", "content": "Hey"}],
                extra_headers={"X-Session-Id": "session-7"},
                record_response_headers=["x-smg-routed-worker-id", "x-absent"],
            )
            return await async_request_openai_chat_completions(0, request, None, False, 0.0)
        finally:
            await runner.cleanup()

    output = asyncio.run(run())

    assert output.success, output.error
    assert received["headers"]["X-Session-Id"] == "session-7"
    assert received["body"]["messages"] == [
        {"role": "user", "content": "Hello"},
        {"role": "assistant", "content": "Hey"},
        {"role": "user", "content": "And now?"},
    ]
    assert output.cached_tokens == 96
    assert output.prompt_len == 120
    assert output.response_headers == {"x-smg-routed-worker-id": "worker-2"}


def _start_fake_chat_server(received):
    """An OpenAI chat server on a thread; every response reports half its prompt as cached."""

    async def handler(request):
        body = await request.json()
        received.append((request.headers.get("X-Session-Id"), len(body["messages"])))
        response = web.StreamResponse(headers={"x-smg-routed-worker-id": "worker-0"})
        await response.prepare(request)
        prompt_tokens = 10 * len(body["messages"])
        chunks = [
            {"choices": [{"delta": {"content": "ok"}}]},
            {
                "choices": [],
                "usage": {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": 1,
                    "prompt_tokens_details": {"cached_tokens": prompt_tokens // 2},
                },
            },
        ]
        for chunk in chunks:
            await response.write(f"data: {json.dumps(chunk)}\n\n".encode())
        await response.write(b"data: [DONE]\n\n")
        return response

    loop = asyncio.new_event_loop()
    ready = threading.Event()
    state = {}

    async def serve():
        app = web.Application()
        app.router.add_post("/v1/chat/completions", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        state["port"] = site._server.sockets[0].getsockname()[1]
        state["runner"] = runner
        ready.set()

    thread = threading.Thread(target=lambda: (loop.run_until_complete(serve()), loop.run_forever()), daemon=True)
    thread.start()
    ready.wait(10)

    def stop():
        asyncio.run_coroutine_threadsafe(state["runner"].cleanup(), loop).result(10)
        loop.call_soon_threadsafe(loop.stop)

    return state["port"], stop


def test_cli_multi_turn_writes_session_outputs_and_cache_hit_rate(sharegpt_file, tmp_path):
    received = []
    port, stop = _start_fake_chat_server(received)
    output_file = tmp_path / "out.json"
    env = dict(os.environ, PYTHONPATH=os.path.join(os.path.dirname(__file__), "..", "src"))
    try:
        result = subprocess.run(
            [
                sys.executable, "-m", "flexible_inference_benchmark.main", "benchmark",
                "--backend", "openai-chat", "--base-url", f"http://127.0.0.1:{port}",
                "--endpoint", "/v1/chat/completions", "--model", "model", "--tokenizer", "gpt2",
                "--dataset", "sharegpt", "--dataset-path", sharegpt_file, "--seed", "1",
                "--multi-turn", "--num-sessions", "4", "--max-turns-per-session", "3",
                "--system-prompt-len", "50", "--system-prompt-groups", "2",
                "--record-response-header", "x-smg-routed-worker-id",
                "--num-validation-reqs", "0", "--disable-tqdm", "--output-file", str(output_file),
            ],
            env=env, capture_output=True, text=True, timeout=300,
        )
    finally:
        stop()

    assert result.returncode == 0, result.stdout + result.stderr
    output = json.loads(output_file.read_text())
    outputs = output["outputs"]
    assert output["multi_turn"] is True
    assert len(outputs) == len(output["inputs"]) == len(received)
    assert {o["session_id"] for o in outputs} == {sid for sid, _ in received}
    assert len({o["session_id"] for o in outputs}) == 4
    for o in outputs:
        assert o["success"]
        assert o["response_headers"] == {"x-smg-routed-worker-id": "worker-0"}
        assert o["cached_tokens"] == o["prompt_len"] // 2
    # One system message, then a user and an assistant message per earlier turn.
    for sid in {sid for sid, _ in received}:
        assert sorted(n for s, n in received if s == sid) == [2 * t + 2 for t in range(len([s for s, _ in received if s == sid]))]
    assert "Prefix cache hit rate" in result.stdout


def test_cli_single_turn_benchmark_still_validates_and_runs(tmp_path):
    received = []
    port, stop = _start_fake_chat_server(received)
    output_file = tmp_path / "out.json"
    env = dict(os.environ, PYTHONPATH=os.path.join(os.path.dirname(__file__), "..", "src"))
    try:
        result = subprocess.run(
            [
                sys.executable, "-m", "flexible_inference_benchmark.main", "benchmark",
                "--backend", "openai-chat", "--base-url", f"http://127.0.0.1:{port}",
                "--endpoint", "/v1/chat/completions", "--model", "model", "--tokenizer", "gpt2",
                "--dataset", "random", "-n", "3", "--seed", "1", "--num-validation-reqs", "2",
                "--disable-tqdm", "--output-file", str(output_file),
            ],
            env=env, capture_output=True, text=True, timeout=300,
        )
    finally:
        stop()

    assert result.returncode == 0, result.stdout + result.stderr
    output = json.loads(output_file.read_text())
    assert "multi_turn" not in output
    assert len(output["outputs"]) == 3
    assert all(o["success"] for o in output["outputs"])
    # Two validation requests, then the three benchmark requests, none of them with a session header.
    assert received == [(None, 1)] * 5
