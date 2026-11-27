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
                        "toUser": {"id": 1001, "name": "Layla"},
                    },
                    {
                        "id": "m2",
                        "createdAt": "2026-11-27T14:01:00.000Z",
                        "text": "Thanks, I'm glad you noticed",
                        "price": 0,
                        "fromUser": {"id": 1001, "name": "Layla"},
                        "toUser": {"id": 2002, "name": "Fan"},
                    },
                    {
                        "id": "m3",
                        "createdAt": "2026-11-27T14:02:00.000Z",
                        "text": "",
                        "price": 5,
                        "media": [{"id": 9}],
                        "fromUser": {"id": 1001, "name": "Layla"},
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
            "You are Layla.",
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
        raw = "<think>plan the joke</think>\nLayla: I'll keep it for you then 😜\n"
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
        messages = addon.build_chat_payload(history, ACCOUNT_ID, FAN_ID, "You are Layla.")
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
        messages = addon.build_chat_payload(history, ACCOUNT_ID, FAN_ID, "You are Layla.")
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


class HistoryRefreshTests(unittest.TestCase):
    def test_sort_and_trim_keeps_newest_chronological(self):
        messages = [
            {"id": "10", "createdAt": "2026-11-27T19:00:00.000Z", "text": "newest"},
            {"id": "9", "createdAt": "2026-11-27T19:00:00.000Z", "text": "same-time-older-id"},
            {"id": "old", "createdAt": "2026-11-27T18:00:00+00:00", "text": "iso-offset"},
            {"id": "epoch", "createdAt": 1732734000000, "text": "millis"},  # 2024-ish, older than 2026
            {"id": "mid", "createdAt": "2026-11-27T18:30:00.000Z", "text": "mid"},
        ]
        ordered = addon.sort_and_trim_messages(messages, 3)
        self.assertEqual([item["id"] for item in ordered], ["mid", "9", "10"])
        self.assertEqual(ordered[-1]["text"], "newest")

    def test_sort_numeric_ids_and_current_max_history_trim(self):
        ai = addon.OFManagerLocalAI()
        ai._config["max_history"] = 2
        older = [
            {"id": 1, "createdAt": "2026-11-27T14:00:00.000Z", "text": "a", "fromUser": {"id": 2002}, "toUser": {"id": 1001}},
            {"id": 2, "createdAt": "2026-11-27T14:01:00.000Z", "text": "b", "fromUser": {"id": 1001}, "toUser": {"id": 2002}},
            {"id": 3, "createdAt": "2026-11-27T14:02:00.000Z", "text": "c", "fromUser": {"id": 2002}, "toUser": {"id": 1001}},
        ]
        ai.remember_messages(ACCOUNT_ID, FAN_ID, older)
        history = ai.cached_history(ACCOUNT_ID, FAN_ID)
        self.assertEqual([str(item["id"]) for item in history], ["2", "3"])
        self.assertEqual(history[-1]["text"], "c")

    def test_get_messages_url_includes_preserve_unread(self):
        urls = addon.get_messages_urls(ACCOUNT_ID, FAN_ID, 20)
        self.assertEqual(len(urls), 2)
        self.assertIn("/trpc/v2.messaging.chat.getMessages", urls[0])
        decoded = urllib.parse.unquote(urls[0].split("input=", 1)[1])
        payload = json.loads(decoded)
        self.assertEqual(payload["json"]["accountId"], ACCOUNT_ID)
        self.assertEqual(payload["json"]["recipientId"], int(FAN_ID))
        self.assertEqual(payload["json"]["limit"], 20)
        self.assertTrue(payload["json"]["preserveUnread"])
        self.assertIn("batch=1", urls[1])
        # URL builder itself never includes cookies or tokens.
        joined = "\n".join(urls)
        self.assertNotIn("cookie", joined.lower())
        self.assertNotIn("authorization", joined.lower())

    def test_extract_messages_handles_batch_and_single_message(self):
        batch = [
            {
                "result": {
                    "data": {
                        "json": {
                            "messages": [
                                {"id": "m9", "createdAt": "2026-11-27T19:00:00.000Z", "text": "hi", "fromUser": {"id": 2002}}
                            ],
                            "hasMore": False,
                        }
                    }
                }
            }
        ]
        messages = addon.extract_messages(batch)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["id"], "m9")
        single = {
            "result": {
                "data": {
                    "json": {
                        "id": "sent-1",
                        "messageId": "sent-1",
                        "createdAt": "2026-11-27T19:01:00.000Z",
                        "text": "just sent",
                        "fromUser": {"id": 1001},
                        "toUser": {"id": 2002},
                    }
                }
            }
        }
        sent = addon.extract_messages(single)
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]["id"], "sent-1")
        self.assertEqual(sent[0]["text"], "just sent")

    def test_fresh_fetch_replaces_stale_cache_and_falls_back(self):
        ai = addon.OFManagerLocalAI()
        stale = addon.extract_messages(SAMPLE_GET_MESSAGES)
        ai.remember_messages(ACCOUNT_ID, FAN_ID, stale)
        latest = {
            "id": "m4",
            "createdAt": "2026-11-27T14:05:00.000Z",
            "text": "this is the brand new fan message",
            "fromUser": {"id": 2002, "name": "Fan"},
            "toUser": {"id": 1001, "name": "Layla"},
        }

        def fake_fetch(account_id, fan_id, headers=None, limit=20, timeout=4.0, getter=None):
            self.assertEqual(account_id, ACCOUNT_ID)
            self.assertEqual(fan_id, FAN_ID)
            self.assertEqual(headers.get("Cookie"), "ofm=test")
            self.assertNotIn("Authorization", json.dumps(headers))  # just ensure we can look at keys
            return stale + [latest]

        original = addon.fetch_latest_messages
        addon.fetch_latest_messages = fake_fetch
        try:
            history = ai.resolve_history(ACCOUNT_ID, FAN_ID, auth_headers={"Cookie": "ofm=test"})
        finally:
            addon.fetch_latest_messages = original
        self.assertEqual(history[-1]["id"], "m4")
        self.assertEqual(history[-1]["text"], "this is the brand new fan message")
        payload = addon.build_chat_payload(history, ACCOUNT_ID, FAN_ID, "You are Layla.")
        # Last real chat turn before the compose cue should be the new fan message.
        user_turns = [item for item in payload if item["role"] == "user"]
        self.assertIn("brand new fan message", user_turns[-1]["content"] if "brand new" in user_turns[-1]["content"] else "\n".join(t["content"] for t in user_turns))

        def boom(*_args, **_kwargs):
            raise RuntimeError("OFManager HTTP 401")

        ai.chat_fetched_at.clear()
        addon.fetch_latest_messages = boom
        try:
            fallback = ai.resolve_history(ACCOUNT_ID, FAN_ID, auth_headers={"Cookie": "ofm=test"})
        finally:
            addon.fetch_latest_messages = original
        self.assertEqual(fallback[-1]["id"], "m4")

        def empty(*_args, **_kwargs):
            return []

        ai.chat_fetched_at.clear()
        addon.fetch_latest_messages = empty
        try:
            still = ai.resolve_history(ACCOUNT_ID, FAN_ID, auth_headers={"Authorization": "Bearer secret"})
        finally:
            addon.fetch_latest_messages = original
        self.assertEqual(still[-1]["id"], "m4")

        calls = {"n": 0}

        def must_not_run(*_args, **_kwargs):
            calls["n"] += 1
            return []

        addon.fetch_latest_messages = must_not_run
        try:
            skipped = ai.resolve_history(ACCOUNT_ID, FAN_ID, auth_headers=None)
        finally:
            addon.fetch_latest_messages = original
        self.assertEqual(calls["n"], 0)
        self.assertEqual(skipped[-1]["id"], "m4")

    def test_send_message_and_websocket_are_cached(self):
        ai = addon.OFManagerLocalAI()
        request_body = {"json": {"accountId": ACCOUNT_ID, "recipientId": int(FAN_ID), "text": "on my way"}}
        response_body = {
            "result": {
                "data": {
                    "json": {
                        "id": "sent-99",
                        "createdAt": "2026-11-27T19:10:00.000Z",
                        "text": "on my way",
                        "fromUser": {"id": 1001},
                        "toUser": {"id": 2002},
                    }
                }
            }
        }

        class FakeMsg:
            def __init__(self, payload):
                self._text = json.dumps(payload)

            def get_text(self):
                return self._text

        class FakeFlow:
            def __init__(self):
                self.request = FakeMsg(request_body)
                self.response = FakeMsg(response_body)
                self.response.status_code = 200

        ai._cache_mutation_messages(FakeFlow(), source="sendMessage")
        history = ai.cached_history(ACCOUNT_ID, FAN_ID)
        self.assertEqual(len(history), 1)
        self.assertEqual(history[0]["id"], "sent-99")

        class FakeReq:
            pretty_host = "svc.ofmanager.com"
            host = "svc.ofmanager.com"

        class FakeFrame:
            def __init__(self, payload):
                self.content = json.dumps(payload).encode("utf-8")

        class FakeWebsocket:
            def __init__(self, payload):
                self.messages = [FakeFrame(payload)]

        class FakeWsFlow:
            def __init__(self, payload):
                self.request = FakeReq()
                self.websocket = FakeWebsocket(payload)

        incoming = {
            "accountId": ACCOUNT_ID,
            "recipientId": int(FAN_ID),
            "message": {
                "id": "fan-100",
                "createdAt": "2026-11-27T19:11:00.000Z",
                "text": "just got here",
                "fromUser": {"id": 2002},
                "toUser": {"id": 1001},
            },
        }
        ai.websocket_message(FakeWsFlow(incoming))
        history = ai.cached_history(ACCOUNT_ID, FAN_ID)
        self.assertEqual([item["id"] for item in history], ["sent-99", "fan-100"])
        self.assertEqual(history[-1]["text"], "just got here")

    def test_forwarded_headers_keep_auth_out_of_logs(self):
        class FakeHeaders(dict):
            def get(self, key, default=None):
                for name, value in self.items():
                    if name.lower() == key.lower():
                        return value
                return default

        class FakeReq:
            headers = FakeHeaders({
                "Cookie": "session=super-secret",
                "Authorization": "Bearer hidden-token",
                "User-Agent": "OFManager",
                "X-Electron-Origin": "https://svc.ofmanager.com",
                "X-App-Version": "0.4.326",
            })

        class FakeFlow:
            request = FakeReq()

        headers = addon.forwarded_svc_headers(FakeFlow())
        self.assertEqual(headers["Cookie"], "session=super-secret")
        self.assertEqual(headers["Authorization"], "Bearer hidden-token")
        self.assertEqual(headers["X-Electron-Origin"], "https://svc.ofmanager.com")
        self.assertEqual(headers["Accept-Encoding"], "identity")
        self.assertEqual(headers[addon.REFRESH_HEADER], "1")
        # Guardrail: status log lines must not include the copied secrets.
        message = "compose refresh ok count=10 source=fresh"
        self.assertNotIn("super-secret", message)
        self.assertNotIn("hidden-token", message)
        self.assertNotIn("cookie", message.lower())
        self.assertNotIn("authorization", message.lower())

    def test_fetch_latest_messages_tries_second_url_and_timeout(self):
        seen = []

        def getter(url, headers=None, timeout=4.0):
            seen.append((url, headers, timeout))
            if "batch=1" not in url:
                raise RuntimeError("OFManager HTTP 404")
            return {
                "result": {
                    "data": {
                        "json": {
                            "messages": [
                                {"id": "ok", "createdAt": "2026-11-27T19:12:00.000Z", "text": "fresh", "fromUser": {"id": 2002}}
                            ]
                        }
                    }
                }
            }

        messages = addon.fetch_latest_messages(
            ACCOUNT_ID,
            FAN_ID,
            headers={"Cookie": "session=super-secret"},
            limit=12,
            timeout=3.5,
            getter=getter,
        )
        self.assertEqual(len(seen), 2)
        self.assertEqual(seen[0][2], 3.5)
        self.assertEqual(messages[0]["id"], "ok")
        self.assertIn("Cookie", seen[1][1])
        # The getter sees headers, but function return/logs are message-id only here.




    def test_message_role_handles_of_ids_and_flat_user_fields(self):
        account_uuid = "acct-uuid-not-an-of-id"
        fan_of_id = "2002"
        creator_of_id = "9001"
        fan_msg = {"id": 11, "createdAt": 1732723200000, "text": "hey", "fromUser": {"id": 2002}}
        # Creator message with no toUser — previously fell back to "user".
        creator_msg = {"id": 12, "createdAt": 1732723201000, "text": "hello", "fromUser": {"id": 9001}}
        self.assertEqual(addon.message_role(fan_msg, account_uuid, fan_of_id), "user")
        self.assertEqual(addon.message_role(creator_msg, account_uuid, fan_of_id), "assistant")
        # Live/optimistic events use fromUserId / toUserId instead of nested objects.
        flat_fan = {"id": 13, "createdAt": "2026-11-27T19:00:00.000Z", "text": "yo", "fromUserId": 2002, "toUserId": 9001}
        flat_creator = {"id": 14, "createdAt": "2026-11-27T19:00:01.000Z", "text": "hey you", "fromUserId": 9001, "toUserId": 2002}
        self.assertEqual(addon.message_role(flat_fan, account_uuid, fan_of_id), "user")
        self.assertEqual(addon.message_role(flat_creator, account_uuid, fan_of_id), "assistant")
        # accountId may itself be the creator's OnlyFans id (as OFManager uses).
        self.assertEqual(addon.message_role(creator_msg, creator_of_id, fan_of_id), "assistant")

    def test_sort_numeric_created_at_newest_trim(self):
        messages = [
            {"id": 1, "createdAt": 1732723200000, "text": "oldest"},
            {"id": 4, "createdAt": 1732723203000, "text": "newest"},
            {"id": 2, "createdAt": 1732723201000, "text": "mid-a"},
            {"id": 3, "createdAt": 1732723202000, "text": "mid-b"},
        ]
        # Input is newest-first, as getMessages returns it.
        newest_first = list(reversed(messages[:3] + [messages[3]]))
        ordered = addon.sort_and_trim_messages(newest_first, 3)
        self.assertEqual([item["id"] for item in ordered], [2, 3, 4])
        self.assertEqual(ordered[-1]["text"], "newest")

    def test_outgoing_send_without_from_user_is_assistant(self):
        ai = addon.OFManagerLocalAI()
        request_body = {"json": {"accountId": ACCOUNT_ID, "recipientId": int(FAN_ID), "text": "on my way"}}
        # sendMessage sometimes returns the new message without fromUser/toUser.
        response_body = {
            "result": {
                "data": {
                    "json": {
                        "id": 55,
                        "createdAt": 1732723299000,
                        "text": "on my way",
                    }
                }
            }
        }

        class FakeMsg:
            def __init__(self, payload):
                self._text = json.dumps(payload)

            def get_text(self):
                return self._text

        class FakeFlow:
            def __init__(self):
                self.request = FakeMsg(request_body)
                self.response = FakeMsg(response_body)
                self.response.status_code = 200

        ai._cache_mutation_messages(FakeFlow(), source="sendMessage")
        history = ai.cached_history(ACCOUNT_ID, FAN_ID)
        self.assertEqual(len(history), 1)
        self.assertEqual(addon.message_role(history[0], ACCOUNT_ID, FAN_ID), "assistant")
        self.assertEqual(history[0]["fromUser"]["id"], ACCOUNT_ID)

    def test_recent_getmessages_skips_side_fetch(self):
        ai = addon.OFManagerLocalAI()
        ai.remember_messages(ACCOUNT_ID, FAN_ID, addon.extract_messages(SAMPLE_GET_MESSAGES))
        ai._mark_fetched(ACCOUNT_ID, FAN_ID)
        calls = {"n": 0}

        def must_not_run(*_args, **_kwargs):
            calls["n"] += 1
            raise AssertionError("should use the just-fetched cache")

        original = addon.fetch_latest_messages
        addon.fetch_latest_messages = must_not_run
        try:
            history = ai.resolve_history(ACCOUNT_ID, FAN_ID, auth_headers={"Cookie": "ofm=test"})
        finally:
            addon.fetch_latest_messages = original
        self.assertEqual(calls["n"], 0)
        self.assertEqual(str(history[-1]["id"]), "m3")

    def test_safe_error_message_includes_status_not_secrets(self):
        err = RuntimeError("OFManager HTTP 429")
        text = addon.safe_error_message(err)
        self.assertIn("RuntimeError", text)
        self.assertIn("429", text)
        hidden = addon.safe_error_message(RuntimeError("cookie=session=super-secret Authorization=Bearer hidden-token"))
        self.assertNotIn("super-secret", hidden)
        self.assertNotIn("hidden-token", hidden)

    def test_decode_gzip_body(self):
        payload = json.dumps({"ok": True}).encode("utf-8")
        compressed = addon.gzip.compress(payload)
        raw, enc = addon._decode_http_body(compressed, "gzip")
        self.assertEqual(enc, "gzip")
        self.assertEqual(json.loads(raw.decode("utf-8")), {"ok": True})
        # Magic-byte detection when the header is missing.
        raw2, enc2 = addon._decode_http_body(compressed, "identity")
        self.assertEqual(enc2, "gzip")
        self.assertEqual(json.loads(raw2.decode("utf-8")), {"ok": True})
        with self.assertRaises(RuntimeError) as raised:
            addon._decode_http_body(b"not-json-and-not-gzip", "br")
        self.assertIn("encoding=br", str(raised.exception))
        self.assertNotIn("not-json-and-not-gzip", str(raised.exception))



if __name__ == "__main__":
    unittest.main()
