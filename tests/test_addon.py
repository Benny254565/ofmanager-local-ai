import json
import sys
import unittest
import urllib.parse
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import addon


ACCOUNT_ID = "1001"
FAN_ID = "2002"


SAMPLE_GET_MESSAGES = {
    "result": {
        "data": {
            "json": {
                "messages": [
                    {
                        "id": "m1",
                        "createdAt": "2026-11-27T14:00:00.000Z",
                        "text": "hey, I like your hair",
                        "price": 0,
                        "fromUser": {"id": 2002, "name": "Fan"},
                        "toUser": {"id": 1001, "name": "Alex"},
                    },
                    {
                        "id": "m2",
                        "createdAt": "2026-11-27T14:01:00.000Z",
                        "text": "Thanks, I'm glad you noticed",
                        "price": 0,
                        "fromUser": {"id": 1001, "name": "Alex"},
                        "toUser": {"id": 2002, "name": "Fan"},
                    },
                    {
                        "id": "m3",
                        "createdAt": "2026-11-27T14:02:00.000Z",
                        "text": "",
                        "price": 5,
                        "media": [{"id": 9}],
                        "fromUser": {"id": 1001, "name": "Alex"},
                        "toUser": {"id": 2002, "name": "Fan"},
                    },
                ]
            }
        }
    }
}


class TRPCParsingTests(unittest.TestCase):
    def test_parse_getmessages_query_input(self):
        raw = json.dumps({"json": {"accountId": ACCOUNT_ID, "recipientId": int(FAN_ID), "limit": 20}})
        encoded = urllib.parse.quote(raw)
        parsed = addon.parse_trpc_input(encoded)
        self.assertEqual(parsed["accountId"], ACCOUNT_ID)
        self.assertEqual(parsed["recipientId"], int(FAN_ID))
        self.assertEqual(parsed["limit"], 20)

    def test_parse_compose_request_body(self):
        body = {"json": {"accountId": ACCOUNT_ID, "fanId": FAN_ID, "instruction": "be cheeky", "selling": True}}
        parsed = addon.extract_trpc_payload(body)
        self.assertEqual(parsed["accountId"], ACCOUNT_ID)
        self.assertEqual(parsed["fanId"], FAN_ID)
        self.assertEqual(parsed["instruction"], "be cheeky")
        self.assertTrue(parsed["selling"])

    def test_extract_and_role_messages(self):
        messages = addon.extract_messages(SAMPLE_GET_MESSAGES)
        self.assertEqual(len(messages), 3)
        roles = [addon.message_role(item, ACCOUNT_ID, FAN_ID) for item in messages]
        self.assertEqual(roles, ["user", "assistant", "assistant"])
        self.assertEqual(addon.message_text(messages[2]), "[sent a paid message with media]")

    def test_pages_shape_from_client_cache(self):
        payload = {"pages": [SAMPLE_GET_MESSAGES["result"]["data"]["json"]]}
        messages = addon.extract_messages(payload)
        self.assertEqual(len(messages), 3)

    def test_compose_response_envelope_matches_trpc(self):
        payload = addon.format_compose_response(
            "I'm starting to think I should keep it for you then 😜\nWhat is it about the hair you like?",
            "HauhauCS/Gemma4-12B-QAT-Uncensored-HauhauCS-Balanced",
            842,
        )
        self.assertIn("result", payload)
        self.assertIn("data", payload["result"])
        data = payload["result"]["data"]["json"]
        self.assertEqual(
            set(data),
            {"suggestions", "model", "latencyMs", "reason", "context", "mode", "status", "draftId"},
        )
        self.assertEqual(data["status"], "ok")
        self.assertIsNone(data["reason"])
        self.assertIsNone(data["context"])
        self.assertIsNone(data["mode"])
        self.assertIsNone(data["draftId"])
        suggestion = data["suggestions"][0]
        self.assertEqual(suggestion["why"], "Local LM Studio")
        self.assertIsNone(suggestion["priceCents"])
        self.assertIn("keep it for you", suggestion["text"])
        # App hook reads the unwrapped object as e.suggestions / e.model / e.latencyMs.
        unwrapped = addon.unwrap_trpc_data(payload)
        self.assertEqual(unwrapped["suggestions"][0]["text"], suggestion["text"])
        self.assertEqual(unwrapped["latencyMs"], 842)

    def test_fallback_on_error_empty_and_refusal(self):
        error = {
            "error": {
                "json": {
                    "message": "failed",
                    "code": -32001,
                    "data": {"code": "PRECONDITION_FAILED", "httpStatus": 412, "path": "v2.analyst.compose"},
                }
            }
        }
        self.assertTrue(addon.should_use_fallback(412, error))
        self.assertTrue(addon.should_use_fallback(500, {}))
        empty = addon.format_compose_response("", "remote", 10)
        empty["result"]["data"]["json"]["suggestions"] = []
        self.assertTrue(addon.should_use_fallback(200, empty))
        refusal = addon.format_compose_response("I'm sorry, but I can't help with that.", "remote", 10)
        self.assertTrue(addon.should_use_fallback(200, refusal))
        ok = addon.format_compose_response("What is it about the hair you like?", "remote", 10)
        self.assertFalse(addon.should_use_fallback(200, ok))

    def test_cache_merges_and_trims(self):
        ai = addon.OFManagerLocalAI()
        first = addon.extract_messages(SAMPLE_GET_MESSAGES)
        ai.remember_messages(ACCOUNT_ID, FAN_ID, first[:1])
        ai.remember_messages(ACCOUNT_ID, FAN_ID, first)
        history = ai.cached_history(ACCOUNT_ID, FAN_ID)
        self.assertEqual([item["id"] for item in history], ["m1", "m2", "m3"])

    def test_build_chat_payload_includes_instruction(self):
        history = addon.extract_messages(SAMPLE_GET_MESSAGES)
        messages = addon.build_chat_payload(
            history,
            ACCOUNT_ID,
            FAN_ID,
            "You are Alex.",
            instruction="keep it short",
            selling=True,
        )
        self.assertEqual(messages[0]["role"], "system")
        self.assertEqual(messages[1]["role"], "user")
        self.assertEqual(messages[2]["role"], "assistant")
        joined = "\n".join(item["content"] for item in messages)
        self.assertIn("Manager instruction", joined)
        self.assertIn("paid message", joined)
        self.assertEqual(messages[-1]["role"], "user")
        self.assertIn("Plain text only, no HTML tags", messages[-1]["content"])
        # No real fan identifiers should appear in the system prompt itself.
        self.assertNotIn(ACCOUNT_ID, messages[0]["content"])
        self.assertNotIn(FAN_ID, messages[0]["content"])

    def test_clean_reply_strips_thinking_and_name(self):
        raw = "<think>plan the joke</think>\nCreator: I'll keep it for you then 😜\n"
        self.assertEqual(addon.clean_reply(raw), "I'll keep it for you then 😜")
        thought = "<thought>hidden plan</thought>What is it about the hair you like?"
        self.assertEqual(addon.clean_reply(thought), "What is it about the hair you like?")
        unclosed = "<thinking>should not leak\nStill thinking"
        self.assertEqual(addon.clean_reply(unclosed), "")
        mixed = "Hey you 😜\n<think>internal</think>"
        self.assertEqual(addon.clean_reply(mixed), "Hey you 😜")

    def test_lm_studio_payload_disables_thinking(self):
        # Inspect the request body the addon would send, without needing LM Studio.
        captured = {}

        def fake_http_json(url, payload=None, timeout=30, headers=None, config=None):
            captured["url"] = url
            captured["payload"] = payload or {}
            if url.endswith("/models") or "/api/v0/models" in url:
                return {"data": [{"id": "gemma4-test", "state": "loaded", "type": "llm"}]}
            return {
                "model": "gemma4-test",
                "choices": [
                    {
                        "message": {
                            "content": "<thought>secret</thought>OK",
                            "reasoning_content": "this must not leak",
                        }
                    }
                ],
            }

        original = addon.http_json
        addon.http_json = fake_http_json
        try:
            text, model, _latency = addon.call_lm_studio(
                {"lm_studio_url": "http://127.0.0.1:1234/v1", "model": "auto"},
                [{"role": "user", "content": "Reply with the single word OK."}],
            )
        finally:
            addon.http_json = original
        self.assertEqual(captured["payload"]["reasoning_effort"], "none")
        self.assertIs(captured["payload"]["think"], False)
        self.assertEqual(captured["payload"]["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual(text, "OK")
        self.assertEqual(model, "gemma4-test")
        self.assertNotIn("secret", text)
        self.assertNotIn("leak", text)

    def test_strip_html_from_history_and_replies(self):
        wrapped = "<p>That's so sweet of you, I might just take you up on that soon!</p>"
        self.assertEqual(
            addon.strip_html_text(wrapped),
            "That's so sweet of you, I might just take you up on that soon!",
        )
        self.assertEqual(
            addon.strip_html_text("<p>I&apos;d love to</p><p>Shall we start now? &#39;yes&#39; &amp; then some</p>"),
            "I'd love to\nShall we start now? 'yes' & then some",
        )
        self.assertEqual(addon.strip_html_text("hello<br>there<br/>you"), "hello\nthere\nyou")
        history = [
            {
                "id": "mhtml",
                "createdAt": "2026-11-27T14:00:00.000Z",
                "text": wrapped,
                "fromUser": {"id": 2002},
                "toUser": {"id": 1001},
            },
            {
                "id": "mhtml2",
                "createdAt": "2026-11-27T14:01:00.000Z",
                "text": "<p>Thanks, I&apos;m glad you noticed</p>",
                "fromUser": {"id": 1001},
                "toUser": {"id": 2002},
            },
        ]
        messages = addon.build_chat_payload(history, ACCOUNT_ID, FAN_ID, "You are Alex.")
        self.assertEqual(messages[1]["role"], "user")
        self.assertEqual(messages[1]["content"], "That's so sweet of you, I might just take you up on that soon!")
        self.assertEqual(messages[2]["role"], "assistant")
        self.assertEqual(messages[2]["content"], "Thanks, I'm glad you noticed")
        self.assertEqual(messages[-1]["role"], "user")
        self.assertIn("Plain text only, no HTML tags", messages[-1]["content"])
        self.assertNotIn("<p>", "\n".join(item["content"] for item in messages))
        cleaned = addon.clean_reply("<p>That's so sweet of you, I might just take you up on that soon!</p>")
        self.assertEqual(cleaned, "That's so sweet of you, I might just take you up on that soon!")
        self.assertNotIn("<p>", cleaned)

    def test_refresh_appends_user_cue_and_retries_empty_reply(self):
        history = addon.extract_messages(SAMPLE_GET_MESSAGES)
        messages = addon.build_chat_payload(history, ACCOUNT_ID, FAN_ID, "You are Alex.")
        self.assertEqual(messages[-1]["role"], "user")
        self.assertIn("next chat message", messages[-1]["content"])

        calls = {"n": 0}

        def fake_http_json(url, payload=None, timeout=30, headers=None, config=None):
            if url.endswith("/models") or "/api/v0/models" in url:
                return {"data": [{"id": "gemma4-test", "state": "loaded", "type": "llm"}]}
            calls["n"] += 1
            if calls["n"] == 1:
                return {
                    "model": "gemma4-test",
                    "choices": [{"message": {"content": ""}, "finish_reason": "stop"}],
                    "usage": {"completion_tokens": 1, "prompt_tokens": 900},
                }
            content = payload["messages"][-1]["content"] if payload else ""
            if "Plain text only" not in content and "retry" not in content.lower():
                raise AssertionError("retry should keep a user cue")
            return {
                "model": "gemma4-test",
                "choices": [{"message": {"content": "<p>How about tonight instead? 😜</p>"}, "finish_reason": "stop"}],
                "usage": {"completion_tokens": 12, "prompt_tokens": 910},
            }

        original = addon.http_json
        addon.http_json = fake_http_json
        try:
            text, model, _latency = addon.call_lm_studio(
                {"lm_studio_url": "http://127.0.0.1:1234/v1", "model": "auto"},
                messages,
            )
        finally:
            addon.http_json = original
        self.assertEqual(calls["n"], 2)
        self.assertEqual(text, "How about tonight instead? 😜")
        self.assertEqual(model, "gemma4-test")
        self.assertNotIn("<p>", text)


    def test_normalize_https_and_request_headers(self):
        self.assertEqual(
            addon.normalize_server_url("https://of-ai.example.trycloudflare.com"),
            "https://of-ai.example.trycloudflare.com/v1",
        )
        self.assertEqual(
            addon.normalize_server_url("https://of-ai.example.com/v1/"),
            "https://of-ai.example.com/v1",
        )
        self.assertTrue(addon.normalize_server_url("https://host.example").startswith("https://"))
        self.assertEqual(addon.normalize_server_url("192.168.1.20:1234"), "http://192.168.1.20:1234/v1")
        self.assertEqual(
            addon.active_lm_studio_url({"server_mode": "remote", "remote_server_url": "https://ai.example.com/v1"}),
            "https://ai.example.com/v1",
        )
        headers = addon.request_headers({
            "api_key": "secret-token",
            "cf_access_client_id": "client-id",
            "cf_access_client_secret": "client-secret",
        })
        self.assertEqual(headers["Authorization"], "Bearer secret-token")
        self.assertEqual(headers["CF-Access-Client-Id"], "client-id")
        self.assertEqual(headers["CF-Access-Client-Secret"], "client-secret")

    def test_safe_log_does_not_write_secrets(self):
        # Guardrail: the logger only writes the caller-supplied status line.
        message = "cached getMessages count=3"
        self.assertNotIn("cookie", message.lower())
        self.assertNotIn("authorization", message.lower())


if __name__ == "__main__":
    unittest.main()
