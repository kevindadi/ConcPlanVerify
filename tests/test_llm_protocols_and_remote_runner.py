"""Offline tests for Responses/Anthropic/ChatCompletions clients, secret redaction, and remote_runner."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from concplan.core.env import redact_secrets
from concplan.core.llm import (
    LlmError,
    _join_endpoint,
    create_llm_client,
)
from concplan.core.llm_trace import LlmTraceRecorder
from concplan.core.models import ModelConfig
from concplan.eval.remote_runner import (
    RemoteExperimentConfig,
    RemoteModelSpec,
    RetryConfig,
    TimeoutConfig,
    run_experiment,
)


class _MockGatewayState:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.requests: list[dict[str, Any]] = []
        self.responses_mode: str = "ok"
        self.anthropic_mode: str = "ok"
        self.fail_429_once: bool = False
        self.slow_sleep_s: float = 0.0
        self.seen_429: int = 0
        self.a0_cir_json: str = json.dumps(
            {
                "program": "task_lock_order",
                "version": "4.0.0",
                "entry": "main::main",
                "modules": [
                    {
                        "name": "main",
                        "resources": [
                            {"name": "a", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                            {"name": "b", "kind": "sync", "type": "Mutex", "mode": "Sync"},
                        ],
                        "functions": [
                            {
                                "name": "main",
                                "kind": "normal",
                                "body": [
                                    {"sid": "s1", "kind": "spawn", "func": "w1", "handle": "h1"},
                                    {"sid": "s2", "kind": "spawn", "func": "w2", "handle": "h2"},
                                    {"sid": "s3", "kind": "join", "handle": "h1"},
                                    {"sid": "s4", "kind": "join", "handle": "h2"},
                                    {"sid": "s5", "kind": "return"},
                                ],
                            },
                            {
                                "name": "w1",
                                "kind": "normal",
                                "body": [
                                    {"sid": "s1", "kind": "mutex_lock", "resource": "a"},
                                    {"sid": "s2", "kind": "mutex_lock", "resource": "b"},
                                    {"sid": "s3", "kind": "mutex_unlock", "resource": "b"},
                                    {"sid": "s4", "kind": "mutex_unlock", "resource": "a"},
                                    {"sid": "s5", "kind": "return"},
                                ],
                            },
                            {
                                "name": "w2",
                                "kind": "normal",
                                "body": [
                                    {"sid": "s1", "kind": "mutex_lock", "resource": "a"},
                                    {"sid": "s2", "kind": "mutex_lock", "resource": "b"},
                                    {"sid": "s3", "kind": "mutex_unlock", "resource": "b"},
                                    {"sid": "s4", "kind": "mutex_unlock", "resource": "a"},
                                    {"sid": "s5", "kind": "return"},
                                ],
                            },
                        ],
                    }
                ],
            }
        )


def _start_mock_server(state: _MockGatewayState) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def _send_json(self, code: int, body: dict[str, Any], headers: dict[str, str] | None = None) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("x-request-id", "mock-req-123")
            for k, v in (headers or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length") or "0")
            body_text = self.rfile.read(length).decode("utf-8") if length else "{}"
            payload = json.loads(body_text)
            hdrs = {k.lower(): v for k, v in self.headers.items()}
            with state.lock:
                state.requests.append({"path": self.path, "headers": hdrs, "body": payload})
                slow = state.slow_sleep_s
                r_mode = state.responses_mode
                a_mode = state.anthropic_mode
                do_429 = state.fail_429_once and state.seen_429 == 0
                if do_429:
                    state.seen_429 += 1

            if slow > 0:
                time.sleep(slow)
            if do_429:
                self._send_json(429, {"error": {"message": "rate limited"}}, headers={"Retry-After": "0"})
                return

            if self.path.endswith("/responses"):
                if r_mode == "401":
                    self._send_json(401, {"error": {"message": f"bad key {hdrs.get('authorization', '')}"}})
                    return
                if r_mode == "503":
                    self._send_json(503, {"error": {"message": "backend unavailable"}})
                    return
                if r_mode == "failed_status":
                    self._send_json(200, {"id": "resp_f", "status": "failed", "error": "boom"})
                    return
                if r_mode == "output_blocks":
                    self._send_json(
                        200,
                        {
                            "id": "resp_blk",
                            "status": "completed",
                            "output": [
                                {"type": "reasoning", "summary": [{"text": "checked locks"}]},
                                {"type": "message", "content": [{"type": "output_text", "text": "BLOCK_OK"}]},
                            ],
                            "usage": {"input_tokens": 11, "output_tokens": 7, "output_tokens_details": {"reasoning_tokens": 3}},
                        },
                    )
                    return
                is_ping = str(payload.get("input", "")).strip() == "ping"
                out_text = "OK" if is_ping else state.a0_cir_json
                self._send_json(
                    200,
                    {
                        "id": "resp_1",
                        "status": "completed",
                        "output_text": out_text,
                        "usage": {"input_tokens": 12, "output_tokens": 5},
                    },
                )
                return

            if self.path.endswith("/messages"):
                if a_mode == "401":
                    self._send_json(401, {"error": {"message": "unauthorized"}})
                    return
                is_ping = "ping" in json.dumps(payload.get("messages", ""))
                out_text = "OK" if is_ping else state.a0_cir_json
                self._send_json(
                    200,
                    {
                        "id": "msg_1",
                        "type": "message",
                        "stop_reason": "end_turn",
                        "content": [
                            {"type": "thinking", "thinking": "verify mutex order"},
                            {"type": "text", "text": out_text},
                        ],
                        "usage": {"input_tokens": 20, "output_tokens": 9, "cache_read_input_tokens": 4},
                    },
                )
                return

            if self.path.endswith("/chat/completions"):
                self._send_json(
                    200,
                    {
                        "id": "chat_1",
                        "choices": [
                            {
                                "finish_reason": "stop",
                                "message": {"role": "assistant", "content": "CHAT_OK", "reasoning_content": "step1"},
                            }
                        ],
                        "usage": {"prompt_tokens": 9, "completion_tokens": 4},
                    },
                )
                return

            self._send_json(404, {"error": {"message": "unknown path"}})

    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    return srv, f"http://127.0.0.1:{port}"


class TestLlmProtocolsAndRemoteRunner(unittest.TestCase):
    def setUp(self) -> None:
        self._saved_env = dict(os.environ)
        self.state = _MockGatewayState()
        self.server, self.base_url = _start_mock_server(self.state)
        self.secret_key = "test-secret-sk-abcdef1234567890"
        os.environ["TEST_GATEWAY_URL"] = self.base_url
        os.environ["TEST_GATEWAY_KEY"] = self.secret_key
        os.environ["TEST_MODEL_RESP"] = "resp-model-x"
        os.environ["TEST_MODEL_ANT"] = "ant-model-y"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        os.environ.clear()
        os.environ.update(self._saved_env)

    def test_join_endpoint_normalization(self) -> None:
        self.assertEqual(_join_endpoint("https://gw.example", "/responses"), "https://gw.example/v1/responses")
        self.assertEqual(_join_endpoint("https://gw.example/", "/messages"), "https://gw.example/v1/messages")
        self.assertEqual(_join_endpoint("https://gw.example/v1", "/responses"), "https://gw.example/v1/responses")
        self.assertEqual(_join_endpoint("https://gw.example/v1/", "/messages"), "https://gw.example/v1/messages")
        self.assertEqual(_join_endpoint("https://gw.example/v1/responses", "/responses"), "https://gw.example/v1/responses")
        self.assertEqual(_join_endpoint("https://gw.example/api/v3", "/chat/completions"), "https://gw.example/api/v3/chat/completions")
        self.assertEqual(_join_endpoint("https://gw.example", "/responses", custom_path="/custom/resp"), "https://gw.example/custom/resp")

    def test_responses_client_headers_parsing_and_inline_system(self) -> None:
        mc = ModelConfig(
            name="r1",
            provider="responses",
            model_id="",
            api_key_env="TEST_GATEWAY_KEY",
            base_url="",
            base_url_env="TEST_GATEWAY_URL",
            model_id_env="TEST_MODEL_RESP",
        )
        self.state.responses_mode = "output_blocks"
        client = create_llm_client(mc, timeout=5.0, max_retries=0)
        text, usage = client.chat("SYS", "USR", temperature=0.2, max_tokens=128)
        self.assertEqual(text, "BLOCK_OK")
        self.assertEqual(usage["input_tokens"], 11)
        self.assertEqual(usage["output_tokens"], 7)
        self.assertEqual(usage["reasoning_tokens"], 3)
        self.assertEqual(usage["reasoning_content"], "checked locks")
        self.assertEqual(usage["request_id"], "mock-req-123")
        req = self.state.requests[-1]
        self.assertEqual(req["path"], "/v1/responses")
        self.assertEqual(req["headers"]["authorization"], f"Bearer {self.secret_key}")
        self.assertEqual(req["body"]["instructions"], "SYS")
        self.assertEqual(req["body"]["input"], "USR")
        self.assertEqual(req["body"]["max_output_tokens"], 128)

        # Inline system mode omits `instructions` and embeds system prompt into `input`.
        os.environ["CONCPLAN_RESPONSES_INLINE_SYSTEM"] = "1"
        client.chat("SYS_INL", "USR_INL")
        req2 = self.state.requests[-1]
        self.assertNotIn("instructions", req2["body"])
        self.assertIn("SYS_INL", req2["body"]["input"])

        # Failed status becomes protocol_error.
        self.state.responses_mode = "failed_status"
        with self.assertRaises(LlmError) as ctx:
            client.chat("S", "U")
        self.assertEqual(ctx.exception.kind, "protocol_error")
        self.assertFalse(ctx.exception.retryable)

    def test_anthropic_auth_modes_thinking_and_usage(self) -> None:
        for auth_mode in ("x-api-key", "bearer", "both"):
            mc = ModelConfig(
                name="a1",
                provider="anthropic",
                model_id="",
                api_key_env="TEST_GATEWAY_KEY",
                base_url="",
                base_url_env="TEST_GATEWAY_URL",
                model_id_env="TEST_MODEL_ANT",
                auth_mode=auth_mode,
                thinking_enabled=(auth_mode == "both"),
            )
            client = create_llm_client(mc, timeout=5.0, max_retries=0)
            text, usage = client.chat("SYS_A", "ping", temperature=0.3, max_tokens=2048)
            self.assertEqual(text, "OK")
            self.assertEqual(usage["input_tokens"], 20)
            self.assertEqual(usage["output_tokens"], 9)
            self.assertEqual(usage["cache_read_input_tokens"], 4)
            self.assertEqual(usage["reasoning_content"], "verify mutex order")
            req = self.state.requests[-1]
            self.assertEqual(req["path"], "/v1/messages")
            self.assertIn("anthropic-version", req["headers"])
            if auth_mode in ("x-api-key", "both"):
                self.assertEqual(req["headers"]["x-api-key"], self.secret_key)
            if auth_mode in ("bearer", "both"):
                self.assertEqual(req["headers"]["authorization"], f"Bearer {self.secret_key}")
            if auth_mode == "both":
                # Thinking enabled must omit temperature and include thinking config.
                self.assertNotIn("temperature", req["body"])
                self.assertEqual(req["body"]["thinking"]["type"], "enabled")
            else:
                self.assertEqual(req["body"]["temperature"], 0.3)

    def test_chat_completions_client(self) -> None:
        mc = ModelConfig(
            name="c1",
            provider="chat_completions",
            model_id="chat-m",
            api_key_env="TEST_GATEWAY_KEY",
            base_url=self.base_url,
        )
        client = create_llm_client(mc, timeout=5.0, max_retries=0)
        text, usage = client.chat("S", "U")
        self.assertEqual(text, "CHAT_OK")
        self.assertEqual(usage["reasoning_content"], "step1")

    def test_retry_backoff_failfast_timeout_and_redaction(self) -> None:
        mc = ModelConfig(
            name="r1",
            provider="responses",
            model_id="resp-m",
            api_key_env="TEST_GATEWAY_KEY",
            base_url=self.base_url,
        )
        # 1. 429 once with Retry-After -> retries and succeeds on attempt 2.
        self.state.fail_429_once = True
        cl = create_llm_client(mc, timeout=5.0, max_retries=2, backoff_base=0.0, backoff_max=0.0)
        text, usage = cl.chat("S", "ping")
        self.assertEqual(text, "OK")
        self.assertEqual(usage["http_attempts"], 2)

        # 2. 401 fails fast (1 attempt only) and scrubs secret API key.
        self.state.requests.clear()
        self.state.responses_mode = "401"
        with self.assertRaises(LlmError) as ctx_401:
            cl.chat("S", "ping")
        self.assertEqual(ctx_401.exception.kind, "auth_error")
        self.assertFalse(ctx_401.exception.retryable)
        self.assertEqual(ctx_401.exception.attempts, 1)
        self.assertEqual(len(self.state.requests), 1)
        self.assertNotIn(self.secret_key, str(ctx_401.exception))
        self.assertIn("[REDACTED]", str(ctx_401.exception))

        # 3. 503 retries up to max_retries+1 and fails with server_error.
        self.state.requests.clear()
        self.state.responses_mode = "503"
        with self.assertRaises(LlmError) as ctx_503:
            cl.chat("S", "ping")
        self.assertEqual(ctx_503.exception.kind, "server_error")
        self.assertTrue(ctx_503.exception.retryable)
        self.assertEqual(ctx_503.exception.attempts, 3)

        # 4. Read timeout classified as timeout.
        self.state.responses_mode = "ok"
        self.state.slow_sleep_s = 0.5
        cl_to = create_llm_client(mc, timeout=0.1, total_timeout=0.3, max_retries=0, backoff_base=0.0)
        with self.assertRaises(LlmError) as ctx_to:
            cl_to.chat("S", "ping")
        self.assertEqual(ctx_to.exception.kind, "timeout")
        self.state.slow_sleep_s = 0.0

        # 5. redact_secrets works in LlmTraceRecorder.
        with tempfile.TemporaryDirectory() as td:
            rec = LlmTraceRecorder(td)
            entry = rec.record(
                provider="responses",
                model_id="resp-m",
                system_prompt="s",
                user_prompt="u",
                response_text="",
                error=f"failed auth Authorization: Bearer {self.secret_key}",
            )
            self.assertNotIn(self.secret_key, entry.error or "")
            raw_json = Path(entry.json_path).read_text(encoding="utf-8")
            self.assertNotIn(self.secret_key, raw_json)
        self.assertNotIn(self.secret_key, redact_secrets(f"x-api-key: {self.secret_key}"))

    def test_remote_runner_dry_run_preflight_execute_timeout_resume_and_retry(self) -> None:
        cfg = RemoteExperimentConfig(
            base_url_env="TEST_GATEWAY_URL",
            api_key_env="TEST_GATEWAY_KEY",
            models=(
                RemoteModelSpec(alias="m_resp", model_id_env="TEST_MODEL_RESP", provider="responses"),
                RemoteModelSpec(alias="m_ant", model_id_env="TEST_MODEL_ANT", provider="anthropic", auth_mode="x-api-key"),
            ),
            task_suite="r4_fixtures",
            task_ids=("task_lock_order",),
            arms=("A0_direct_gen",),
            reps=1,
            min_free_disk_gb=0.01,
            timeouts=TimeoutConfig(request_timeout_s=5.0, total_request_timeout_s=8.0, cell_timeout_s=15.0),
            retries=RetryConfig(max_retries=1, backoff_base_s=0.0, backoff_max_s=0.0),
            data_source_kind="offline_mock_http_test",
        )
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # 1. Dry-run
            s_dry = run_experiment(cfg, out_dir=root / "dry", run_id="dry1", dry_run=True)
            self.assertEqual(s_dry["status"], "dry_run")
            self.assertEqual(s_dry["planned_cells"], 2)
            self.assertTrue((root / "dry" / "matrix_manifest.json").is_file())
            self.assertNotIn(self.secret_key, (root / "dry" / "events.jsonl").read_text(encoding="utf-8"))

            # 2. Preflight with model pings
            s_pf = run_experiment(cfg, out_dir=root / "pf", run_id="pf1", preflight_only=True)
            self.assertEqual(s_pf["status"], "preflight_ok")
            pf_json = json.loads((root / "pf" / "preflight.json").read_text(encoding="utf-8"))
            self.assertTrue(pf_json["model_probes"]["m_resp"]["ok"])
            self.assertTrue(pf_json["model_probes"]["m_ant"]["ok"])

            # 3. Real isolated subprocess run across both protocols
            run_dir = root / "run1"
            s_run = run_experiment(cfg, out_dir=run_dir, run_id="run1")
            self.assertEqual(s_run["status"], "completed")
            self.assertEqual(s_run["completed_cells"], 2)
            self.assertTrue((run_dir / "results.jsonl").is_file())
            rows = [json.loads(ln) for ln in (run_dir / "results.jsonl").read_text(encoding="utf-8").splitlines() if ln.strip()]
            self.assertEqual(len(rows), 2)
            for row in rows:
                self.assertEqual(row["evaluator_status"], "pass")
                self.assertEqual(row["clause_rf"], 1.0)
            self.assertNotIn(self.secret_key, (run_dir / "run.log").read_text(encoding="utf-8"))
            self.assertNotIn(self.secret_key, (run_dir / "events.jsonl").read_text(encoding="utf-8"))

            # 4. Resume skips already completed cells (zero new HTTP requests).
            prev_reqs = len(self.state.requests)
            s_res = run_experiment(cfg, out_dir=run_dir, run_id="run1", resume=True)
            self.assertEqual(s_res["skipped_resumed"], 2)
            self.assertEqual(len(self.state.requests), prev_reqs)

            # 5. Per-cell timeout cleanly kills hung worker, then --resume --retry-failed recovers.
            cfg_to = RemoteExperimentConfig(
                base_url_env="TEST_GATEWAY_URL",
                api_key_env="TEST_GATEWAY_KEY",
                models=(RemoteModelSpec(alias="m_resp", model_id_env="TEST_MODEL_RESP", provider="responses"),),
                task_suite="r4_fixtures",
                task_ids=("task_lock_order",),
                arms=("A0_direct_gen",),
                reps=1,
                min_free_disk_gb=0.01,
                timeouts=TimeoutConfig(request_timeout_s=10.0, total_request_timeout_s=10.0, cell_timeout_s=1.2),
                retries=RetryConfig(max_retries=0, backoff_base_s=0.0, backoff_max_s=0.0),
                data_source_kind="offline_mock_http_test",
            )
            self.state.slow_sleep_s = 5.0
            to_dir = root / "to_run"
            s_to = run_experiment(cfg_to, out_dir=to_dir, run_id="to1")
            self.assertEqual(s_to["timeout_cells"], 1)
            self.state.slow_sleep_s = 0.0

            cfg_rec = RemoteExperimentConfig(
                base_url_env="TEST_GATEWAY_URL",
                api_key_env="TEST_GATEWAY_KEY",
                models=(RemoteModelSpec(alias="m_resp", model_id_env="TEST_MODEL_RESP", provider="responses"),),
                task_suite="r4_fixtures",
                task_ids=("task_lock_order",),
                arms=("A0_direct_gen",),
                reps=1,
                min_free_disk_gb=0.01,
                timeouts=TimeoutConfig(request_timeout_s=5.0, total_request_timeout_s=8.0, cell_timeout_s=15.0),
                retries=RetryConfig(max_retries=0, backoff_base_s=0.0, backoff_max_s=0.0),
                data_source_kind="offline_mock_http_test",
            )
            s_rec = run_experiment(cfg_rec, out_dir=to_dir, run_id="to1", resume=True, retry_failed=True)
            self.assertEqual(s_rec["timeout_cells"], 0)
            self.assertEqual(s_rec["error_cells"], 0)
            self.assertEqual(s_rec["completed_cells"], 1)


if __name__ == "__main__":
    unittest.main()
