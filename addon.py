"""mitmproxy addon: cache OFManager chat history and route AI compose to LM Studio."""

from __future__ import annotations

import gzip
import html
import json
import os
import random
import re
import socket
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    from mitmproxy import http
except ImportError:  # unit tests run without mitmproxy installed
    http = None  # type: ignore[assignment]


def data_dir() -> Path:
    """Project folder in dev; %APPDATA%\\OFManagerLocalAI (or portable exe dir) when packaged."""
    env = os.environ.get("OFM_LOCAL_AI_HOME")
    if env:
        path = Path(env)
        path.mkdir(parents=True, exist_ok=True)
        return path
    return Path(__file__).resolve().parent


def config_path() -> Path:
    return data_dir() / "config.json"


def log_path() -> Path:
    return data_dir() / "proxy.log"


ROOT = data_dir()
CONFIG_PATH = ROOT / "config.json"
LOG_PATH = ROOT / "proxy.log"

COMPOSE_PATH = "/trpc/v2.analyst.compose"
GET_MESSAGES_PATH = "/trpc/v2.messaging.chat.getMessages"
SEND_MESSAGE_PATH = "/trpc/v2.messaging.chat.sendMessage"
RECORD_OUTGOING_PATH = "/trpc/v2.messaging.chat.recordOutgoingMessage"
SVC_HOST = "svc.ofmanager.com"
SVC_ORIGIN = "https://svc.ofmanager.com"
GET_MESSAGES_TIMEOUT = 4.0
REFRESH_HEADER = "X-OFM-Local-AI"
FRESH_CACHE_SECONDS = 5.0
FORWARD_HEADER_NAMES = (
    "cookie",
    "authorization",
    "user-agent",
    "origin",
    "referer",
    "accept",
    "accept-language",
    "trpc-accept",
    "x-trpc-source",
    "x-csrf-token",
    "x-xsrf-token",
    "x-electron-origin",
)
HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "host",
    "content-length",
    "content-encoding",
    "accept-encoding",
}

REFUSAL_PATTERNS = (
    "i can't help",
    "i cannot help",
    "i'm not able to",
    "i am not able to",
    "i won't be able",
    "against my guidelines",
    "against my programming",
    "as an ai",
    "i cannot assist",
    "i can't assist",
    "i must refuse",
    "i'm unable to",
    "i am unable to",
    "cannot generate",
    "can't generate",
    "i cannot write",
    "i can't write that",
    "content policy",
    "won't write sexual",
    "cannot roleplay",
    "i can't roleplay",
    "not able to continue",
    "i'm sorry, but i can't",
    "i am sorry, but i can't",
)

THINK_BLOCK_RE = re.compile(
    r"<\s*(think(?:ing)?|thought)\b[^>]*>.*?<\s*/\s*\1\s*>",
    re.IGNORECASE | re.DOTALL,
)
THINK_OPEN_RE = re.compile(
    r"<\s*(think(?:ing)?|thought)\b[^>]*>.*$",
    re.IGNORECASE | re.DOTALL,
)
STRAY_THINK_TAG_RE = re.compile(
    r"<\s*/?\s*(think(?:ing)?|thought)\b[^>]*>",
    re.IGNORECASE,
)

HTML_BR_RE = re.compile(r"<br\s*/?>", re.IGNORECASE)
HTML_P_BREAK_RE = re.compile(r"</p>\s*<p\b[^>]*>", re.IGNORECASE)
HTML_BLOCK_CLOSE_RE = re.compile(r"</(?:p|div|li|h[1-6]|tr|blockquote|section)>", re.IGNORECASE)
HTML_BLOCK_OPEN_RE = re.compile(r"<(?:p|div|li|h[1-6]|tr|blockquote|section)\b[^>]*>", re.IGNORECASE)
HTML_TAG_RE = re.compile(r"</?\s*[a-zA-Z][^>]*>")
NEXT_REPLY_CUE = (
    "Write your next chat message now as a single ready-to-send reply. "
    "Plain text only, no HTML tags."
)


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


def safe_log(message: str) -> None:
    """Append a status line. Never include tokens, cookies, or chat text."""
    line = f"[{utc_now()}] {message}"
    try:
        with log_path().open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")
    except OSError:
        pass
    print(f"[ofmanager-local-ai] {message}")


def atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    tmp.replace(path)


LOCAL_LM_STUDIO_URL = "http://127.0.0.1:1234/v1"
LOCAL_SERVER_HOSTS = {"127.0.0.1", "localhost", "::1"}
# Health checks and connect attempts must fail quickly when nothing is listening.
# A black-holed port (or a dead system proxy) used to sit on the full read timeout.
LOCAL_HEALTH_CONNECT_TIMEOUT = 0.5
REMOTE_HEALTH_CONNECT_TIMEOUT = 2.0
OFFLINE_CONNECT_TIMEOUT = 2.0


def normalize_server_url(raw: str) -> str:
    """Accept a typed address and return a canonical OpenAI-compat base (.../v1)."""
    text = (raw or "").strip().strip("\"'")
    if not text:
        raise ValueError("Enter a server address, for example 192.168.1.50:1234")
    if "://" not in text:
        text = "http://" + text
    parsed = urllib.parse.urlparse(text)
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("Server address must be an http:// or https:// URL")
    host = (parsed.hostname or "").strip()
    if not host:
        raise ValueError("Couldn't find a hostname in that address")
    port = parsed.port
    if port is None and parsed.scheme == "http":
        port = 1234
    netloc = f"{host}:{port}" if port else host
    return f"{parsed.scheme}://{netloc}/v1"


def display_server_url(url: str) -> str:
    text = (url or "").strip().rstrip("/")
    if text.endswith("/v1"):
        text = text[:-3].rstrip("/")
    return text or url


def is_local_server_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse(normalize_server_url(url) if "://" not in (url or "") else url)
    except ValueError:
        parsed = urllib.parse.urlparse(url or "")
    return (parsed.hostname or "").lower() in LOCAL_SERVER_HOSTS


def split_server_host_port(url: str) -> tuple[str, int]:
    """Return the host and TCP port for an OpenAI-compatible base URL."""
    text = (url or "").strip()
    if text and "://" not in text:
        try:
            text = normalize_server_url(text)
        except ValueError:
            pass
    parsed = urllib.parse.urlparse(text)
    host = parsed.hostname or ""
    if parsed.port:
        port = int(parsed.port)
    elif parsed.scheme == "https":
        port = 443
    elif parsed.scheme == "http":
        port = 80
    else:
        port = 0
    return host, port


def health_connect_timeout(url: str) -> float:
    """Short connect budget so an offline server cannot stall the UI."""
    return LOCAL_HEALTH_CONNECT_TIMEOUT if is_local_server_url(url) else REMOTE_HEALTH_CONNECT_TIMEOUT


def tcp_reachable(host: str, port: int, timeout: float) -> bool:
    """True when a TCP handshake to host:port finishes within timeout."""
    if not host or port <= 0:
        return False
    try:
        with socket.create_connection((host, port), timeout=max(0.05, float(timeout))):
            return True
    except OSError:
        return False


def is_offline_error(exc: BaseException) -> bool:
    """Connection failures that will not succeed if retried immediately."""
    if isinstance(exc, urllib.error.HTTPError):
        return False
    text = str(exc).lower()
    if any(token in text for token in ("not reachable", "connection refused", "actively refused", "10061", "unreachable")):
        return True
    if isinstance(exc, ConnectionError):
        return True
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, ConnectionError):
            return True
        reason_text = str(reason or text).lower()
        if any(token in reason_text for token in ("refused", "unreachable", "not reachable", "network is unreachable", "no route")):
            return True
    return False


def compose_failure_copy(config: dict[str, Any] | None, exc: BaseException) -> tuple[str, str]:
    """User-facing compose error text and a short reason label."""
    config = config or {}
    remote = str(config.get("server_mode") or "local").strip().lower() == "remote"
    detail = str(exc).lower()
    offline = is_offline_error(exc) or any(
        token in detail
        for token in ("10061", "refused", "unreachable", "timed out", "timeout", "failed to establish", "not reachable")
    )
    if remote:
        if offline:
            return (
                "The remote AI server isn't reachable. Check the address, tunnel, and that a model is loaded, then try again.",
                "Remote AI server unavailable",
            )
        return (
            "The remote AI server didn't return a reply. Check the address, API token, and that a model is loaded, then try again.",
            "Remote AI server error",
        )
    if offline:
        return (
            "Local LM Studio isn't running or didn't return a reply. Start the server in LM Studio, load a model, then try again.",
            "Local LM Studio unavailable",
        )
    return (
        "The local model didn't return a reply. Click the AI button again, or check that LM Studio still has a model loaded.",
        "Local LM Studio unavailable",
    )


def active_lm_studio_url(config: dict[str, Any] | None) -> str:
    config = config or {}
    mode = str(config.get("server_mode") or "local").strip().lower()
    if mode == "remote":
        raw = str(config.get("remote_server_url") or "").strip()
        if raw:
            return normalize_server_url(raw)
    return LOCAL_LM_STUDIO_URL


def load_config(path: Path | None = None) -> dict[str, Any]:
    path = path or config_path()
    defaults = {
        "mode": "fallback",
        "server_mode": "local",
        "remote_server_url": "",
        "lm_studio_url": LOCAL_LM_STUDIO_URL,
        "api_key": "",
        "cf_access_client_id": "",
        "cf_access_client_secret": "",
        "api_headers": {},
        "model": "auto",
        "temperature": 0.7,
        "top_p": 0.9,
        "top_k": 64,
        "min_p": 0.05,
        "repeat_penalty": 1.1,
        "max_tokens": 220,
        "timeout_seconds": 90,
        "max_history": 40,
        "system_prompt": "You are Layla Dai. Write short, flirty, natural chat replies in the first person.",
    }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            defaults.update(data)
    except (OSError, json.JSONDecodeError):
        pass
    mode = str(defaults.get("mode") or "fallback").strip().lower()
    defaults["mode"] = "always" if mode == "always" else "fallback"
    server_mode = str(defaults.get("server_mode") or "local").strip().lower()
    defaults["server_mode"] = "remote" if server_mode == "remote" else "local"
    remote = str(defaults.get("remote_server_url") or "").strip()
    if remote:
        try:
            defaults["remote_server_url"] = normalize_server_url(remote)
        except ValueError:
            defaults["remote_server_url"] = remote
    try:
        defaults["lm_studio_url"] = active_lm_studio_url(defaults)
    except ValueError:
        defaults["lm_studio_url"] = LOCAL_LM_STUDIO_URL
    return defaults


def extract_trpc_payload(data: Any) -> dict[str, Any]:
    """Unwrap tRPC {json: {...}} wrappers and batch envelopes."""
    if isinstance(data, list) and data:
        return extract_trpc_payload(data[0])
    if not isinstance(data, dict):
        return {}
    if "json" in data and isinstance(data["json"], dict):
        inner = data["json"]
        interesting = ("accountId", "fanId", "recipientId", "instruction", "selling", "messages", "suggestions")
        if any(key in inner for key in interesting):
            return inner
        nested = extract_trpc_payload(inner)
        return nested or inner
    if "0" in data:
        return extract_trpc_payload(data["0"])
    return data


def parse_trpc_input(raw: str | None) -> dict[str, Any]:
    if not raw:
        return {}
    text = raw.strip()
    if not text:
        return {}
    candidates = [text, urllib.parse.unquote(text)]
    for candidate in candidates:
        try:
            parsed = json.loads(candidate)
        except json.JSONDecodeError:
            continue
        payload = extract_trpc_payload(parsed)
        if payload:
            return payload
        if isinstance(parsed, dict):
            return parsed
    return {}


def unwrap_trpc_data(payload: Any) -> dict[str, Any]:
    """Return the inner data object from a tRPC success or error envelope."""
    if not isinstance(payload, dict):
        return {}
    if "error" in payload and isinstance(payload["error"], dict):
        error = payload["error"]
        if isinstance(error.get("json"), dict):
            return {"error": error["json"]}
        return {"error": error}
    if "result" in payload and isinstance(payload["result"], dict):
        data = payload["result"].get("data", payload["result"])
        if isinstance(data, dict) and "json" in data:
            data = data["json"]
        return data if isinstance(data, dict) else {}
    if "json" in payload and isinstance(payload["json"], dict):
        return payload["json"]
    return payload


def cache_key(account_id: Any, fan_id: Any) -> str | None:
    account = "" if account_id is None else str(account_id).strip()
    fan = "" if fan_id is None else str(fan_id).strip()
    if not account or not fan:
        return None
    return f"{account}:{fan}"


def input_ids(payload: dict[str, Any]) -> tuple[str | None, str | None]:
    account_id = payload.get("accountId")
    fan_id = payload.get("fanId", payload.get("recipientId"))
    key = cache_key(account_id, fan_id)
    if not key:
        return None, None
    account, fan = key.split(":", 1)
    return account, fan


def extract_messages(payload: Any) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        messages: list[dict[str, Any]] = []
        for item in payload:
            messages.extend(extract_messages(item))
        return messages
    data = unwrap_trpc_data(payload) if isinstance(payload, dict) and ("result" in payload or "json" in payload or "error" in payload) else payload
    if not isinstance(data, dict):
        # A bare unwrapped page might already be the dict we want.
        if isinstance(payload, dict):
            data = payload
        else:
            return []
    messages: list[dict[str, Any]] = []
    if isinstance(data.get("messages"), list):
        messages.extend(item for item in data["messages"] if isinstance(item, dict))
    pages = data.get("pages")
    if isinstance(pages, list):
        for page in pages:
            if isinstance(page, dict) and isinstance(page.get("messages"), list):
                messages.extend(item for item in page["messages"] if isinstance(item, dict))
    if not messages and isinstance(data.get("message"), dict):
        messages.append(data["message"])
    if not messages and is_message_like(data):
        messages.append(normalize_message(data))
    return [normalize_message(item) for item in messages]


def is_message_like(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    if item.get("id") is None and item.get("messageId") is None:
        return False
    return any(key in item for key in ("fromUser", "toUser", "text", "createdAt", "created_at", "timestamp", "media"))


def normalize_message(
    item: dict[str, Any],
    account_id: str | None = None,
    fan_id: str | None = None,
    outgoing: bool = False,
) -> dict[str, Any]:
    item = dict(item)
    if item.get("id") is None and item.get("messageId") is not None:
        item["id"] = item["messageId"]
    if not isinstance(item.get("fromUser"), dict) and item.get("fromUserId") is not None:
        item["fromUser"] = {"id": item["fromUserId"]}
    if not isinstance(item.get("toUser"), dict) and item.get("toUserId") is not None:
        item["toUser"] = {"id": item["toUserId"]}
    if outgoing:
        if not isinstance(item.get("fromUser"), dict) and account_id:
            item["fromUser"] = {"id": account_id}
        if not isinstance(item.get("toUser"), dict) and fan_id:
            item["toUser"] = {"id": fan_id}
    return item


def message_party_ids(message: dict[str, Any]) -> tuple[Any, Any]:
    """Return (from_id, to_id) from the OFManager / OnlyFans message shapes we have seen."""
    message = normalize_message(message)
    from_user = message.get("fromUser") if isinstance(message.get("fromUser"), dict) else {}
    to_user = message.get("toUser") if isinstance(message.get("toUser"), dict) else {}
    from_id = (
        from_user.get("id")
        if from_user.get("id") is not None
        else message.get("fromUserId", message.get("fromId", message.get("senderId", message.get("authorId"))))
    )
    to_id = (
        to_user.get("id")
        if to_user.get("id") is not None
        else message.get("toUserId", message.get("toId", message.get("recipientId")))
    )
    return from_id, to_id


def _ids_match(left: Any, right: Any) -> bool:
    if left is None or right is None:
        return False
    return str(left).strip() == str(right).strip()


def message_role(message: dict[str, Any], account_id: str | None, fan_id: str | None) -> str:
    """Return 'assistant' for Layla/creator messages and 'user' for the fan."""
    from_id, to_id = message_party_ids(message)
    if fan_id and _ids_match(from_id, fan_id):
        return "user"
    # In a 1:1 chat, any sender that is not the fan is the creator — even when
    # accountId is an OFManager id that does not match fromUser.id (the OF id).
    if fan_id and from_id is not None and not _ids_match(from_id, fan_id):
        return "assistant"
    if fan_id and _ids_match(to_id, fan_id):
        return "assistant"
    if account_id and _ids_match(from_id, account_id):
        return "assistant"
    if account_id and _ids_match(to_id, account_id):
        return "user"
    flag = message.get("isFromMe", message.get("isOwn"))
    if flag is True:
        return "assistant"
    if flag is False:
        return "user"
    return "user"


def history_role_summary(history: list[dict[str, Any]], account_id: str | None, fan_id: str | None) -> str:
    roles = [message_role(item, account_id, fan_id) for item in history if message_text(item)]
    if not roles:
        return "roles=none last=n/a"
    return "roles=" + ",".join(roles) + f" last={roles[-1]}"


def strip_html_text(text: str) -> str:
    """Turn OFManager HTML chat text into plain text for the model."""
    if not text:
        return ""
    out = text.replace("\r\n", "\n").replace("\r", "\n")
    out = HTML_BR_RE.sub("\n", out)
    out = HTML_P_BREAK_RE.sub("\n", out)
    out = HTML_BLOCK_CLOSE_RE.sub("\n", out)
    out = HTML_BLOCK_OPEN_RE.sub("", out)
    out = HTML_TAG_RE.sub("", out)
    out = html.unescape(out)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in out.split("\n")]
    compact: list[str] = []
    for line in lines:
        if line or (compact and compact[-1]):
            compact.append(line)
    while compact and not compact[-1]:
        compact.pop()
    return "\n".join(compact).strip()


def message_text(message: dict[str, Any]) -> str:
    text = strip_html_text(str(message.get("text") or ""))
    if text:
        return text
    price = message.get("price")
    try:
        priced = isinstance(price, (int, float)) and price > 0
    except TypeError:
        priced = False
    media = message.get("media")
    has_media = isinstance(media, list) and len(media) > 0
    if priced and has_media:
        return "[sent a paid message with media]"
    if priced:
        return "[sent a paid message]"
    if has_media:
        return "[sent media]"
    return ""


def _timestamp_ms(value: Any) -> float:
    """Best-effort message time as milliseconds since epoch, for chronological sorting."""
    if value is None or value == "":
        return 0.0
    if isinstance(value, bool):
        return 0.0
    if isinstance(value, (int, float)):
        return _numeric_timestamp_ms(float(value))
    text = str(value).strip()
    if not text:
        return 0.0
    try:
        return _numeric_timestamp_ms(float(text))
    except ValueError:
        pass
    iso = text
    if iso.endswith("Z"):
        iso = iso[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(iso)
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp() * 1000.0


def _numeric_timestamp_ms(value: float) -> float:
    if value > 1e12:
        return value
    if value > 1e9:
        return value * 1000.0
    return value


def _id_sort_key(value: Any) -> tuple[int, int, str]:
    if value is None or value == "":
        return (2, 0, "")
    text = str(value).strip()
    try:
        return (0, int(text), "")
    except ValueError:
        try:
            return (0, int(float(text)), "")
        except ValueError:
            return (1, 0, text)


def message_sort_key(item: dict[str, Any]) -> tuple[float, tuple[int, int, str]]:
    created = item.get("createdAt", item.get("created_at", item.get("timestamp")))
    return (_timestamp_ms(created), _id_sort_key(item.get("id")))


def history_limit(config: dict[str, Any] | None = None) -> int:
    raw = (config or {}).get("max_history", 40)
    try:
        limit = int(raw)
    except (TypeError, ValueError):
        limit = 40
    return max(1, limit)


def sort_and_trim_messages(messages: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    """Deduplicate, sort oldest → newest, and keep the newest `limit` messages."""
    unique: dict[str, dict[str, Any]] = {}
    anonymous = 0
    for item in messages:
        mid = item.get("id")
        if mid is None or mid == "":
            anonymous += 1
            key = f"anon-{anonymous}-{item.get('createdAt')}"
        else:
            key = str(mid)
        unique[key] = item
    ordered = sorted(unique.values(), key=message_sort_key)
    if limit > 0:
        ordered = ordered[-limit:]
    return ordered


def format_compose_response(
    text: str,
    model: str | None,
    latency_ms: int,
    why: str = "Local LM Studio",
) -> dict[str, Any]:
    body = {
        "suggestions": [
            {
                "text": text,
                "why": why,
                "priceCents": None,
            }
        ],
        "model": model,
        "latencyMs": int(latency_ms),
        "reason": None,
        "context": None,
        "mode": None,
        "status": "ok",
        "draftId": None,
    }
    return {"result": {"data": {"json": body}}}


def suggestion_texts(payload: Any) -> list[str]:
    data = unwrap_trpc_data(payload)
    suggestions = data.get("suggestions") if isinstance(data, dict) else None
    if not isinstance(suggestions, list):
        return []
    texts: list[str] = []
    for item in suggestions:
        if isinstance(item, dict):
            text = str(item.get("text") or "").strip()
            if text:
                texts.append(text)
        elif isinstance(item, str) and item.strip():
            texts.append(item.strip())
    return texts


def is_refusal_text(text: str) -> bool:
    lowered = text.lower().strip()
    if not lowered:
        return True
    return any(pattern in lowered for pattern in REFUSAL_PATTERNS)


def should_use_fallback(status_code: int, payload: Any) -> bool:
    if status_code != 200:
        return True
    if not isinstance(payload, dict):
        return True
    if payload.get("error"):
        return True
    data = unwrap_trpc_data(payload)
    if isinstance(data, dict) and data.get("error"):
        return True
    texts = suggestion_texts(payload)
    if not texts:
        return True
    return all(is_refusal_text(text) for text in texts)


def clean_reply(text: str) -> str:
    cleaned = THINK_BLOCK_RE.sub("", text or "")
    cleaned = THINK_OPEN_RE.sub("", cleaned)
    cleaned = STRAY_THINK_TAG_RE.sub("", cleaned)
    cleaned = strip_html_text(cleaned)
    cleaned = cleaned.replace("```", "").strip()
    if cleaned.startswith(("\"", "'", "“")) and cleaned.endswith(("\"", "'", "”")) and len(cleaned) > 1:
        cleaned = cleaned[1:-1].strip()
    for prefix in ("Layla:", "Layla Dai:", "Assistant:", "AI:"):
        if cleaned.lower().startswith(prefix.lower()):
            cleaned = cleaned[len(prefix):].strip()
    lines = [line.rstrip() for line in cleaned.splitlines()]
    while lines and not lines[0].strip():
        lines.pop(0)
    while lines and not lines[-1].strip():
        lines.pop()
    # Keep a short chat-style reply; drop trailing option lists if the model rambles.
    compact: list[str] = []
    for line in lines:
        if re.match(r"^\s*(\d+[\).:-]|option\s*\d+)", line, re.IGNORECASE) and compact:
            break
        compact.append(line)
        if len("\n".join(compact)) > 500:
            break
    return "\n".join(compact).strip()


def merge_consecutive_turns(messages: list[dict[str, str]]) -> list[dict[str, str]]:
    merged: list[dict[str, str]] = []
    for item in messages:
        role = item.get("role") or "user"
        content = item.get("content") or ""
        if not content:
            continue
        if merged and merged[-1]["role"] == role:
            merged[-1]["content"] = (merged[-1]["content"] + "\n" + content).strip()
        else:
            merged.append({"role": role, "content": content})
    return merged


def build_chat_payload(
    history: list[dict[str, Any]],
    account_id: str | None,
    fan_id: str | None,
    system_prompt: str,
    instruction: str | None = None,
    selling: bool = False,
    avoid_replies: list[str] | None = None,
) -> list[dict[str, str]]:
    messages = [{"role": "system", "content": system_prompt}]
    for item in history:
        content = message_text(item)
        if not content:
            continue
        messages.append(
            {
                "role": message_role(item, account_id, fan_id),
                "content": content,
            }
        )
    extras: list[str] = []
    if instruction and instruction.strip():
        extras.append(f"Manager instruction: {instruction.strip()}")
    if selling:
        extras.append(
            "The manager wants this reply to gently steer towards a paid message or tip, without being pushy."
        )
    if extras:
        messages.append({"role": "system", "content": "\n".join(extras)})
    if len(messages) == 1:
        messages.append(
            {
                "role": "user",
                "content": "No recent chat history was available. Write a short, warm, in-character greeting. Plain text only, no HTML tags.",
            }
        )
    messages = merge_consecutive_turns(messages)
    # If the last cached turn is already from Layla, a regenerate/refresh would
    # otherwise end on an assistant message and Gemma often returns only EOS.
    cue = NEXT_REPLY_CUE
    avoided = [strip_html_text(item) for item in (avoid_replies or []) if item and item.strip()]
    avoided = [item for item in avoided if item][-3:]
    if avoided:
        cue += " Give a different reply than before, not a rephrase of the previous draft."
    if not messages or messages[-1]["role"] != "user" or avoided:
        if messages and messages[-1]["role"] == "user" and avoided:
            messages[-1]["content"] = (messages[-1]["content"] + "\n" + cue).strip()
        else:
            messages.append({"role": "user", "content": cue})
    return messages


def request_headers(config: dict[str, Any] | None = None) -> dict[str, str]:
    """Headers for the OpenAI-compatible server, including optional Bearer / Cloudflare Access."""
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    config = config or {}
    extra = config.get("api_headers")
    if isinstance(extra, dict):
        for key, value in extra.items():
            name = str(key or "").strip()
            if name and value not in (None, ""):
                headers[name] = str(value)
    token = str(config.get("api_key") or config.get("bearer_token") or "").strip()
    if token and not any(k.lower() == "authorization" for k in headers):
        headers["Authorization"] = token if token.lower().startswith("bearer ") else f"Bearer {token}"
    cf_id = str(config.get("cf_access_client_id") or "").strip()
    cf_secret = str(config.get("cf_access_client_secret") or "").strip()
    if cf_id:
        headers["CF-Access-Client-Id"] = cf_id
    if cf_secret:
        headers["CF-Access-Client-Secret"] = cf_secret
    return headers


def http_json(
    url: str,
    payload: dict[str, Any] | None = None,
    timeout: float = 30,
    headers: dict[str, str] | None = None,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    data = None if payload is None else json.dumps(payload).encode("utf-8")
    request = urllib.request.Request(url, data=data, method="GET" if payload is None else "POST")
    merged = request_headers(config)
    if headers:
        merged.update(headers)
    for key, value in merged.items():
        request.add_header(key, value)
    # Direct connection. urllib would otherwise honor a system/env proxy, and a
    # dead proxy turns "LM Studio isn't running" into a multi-second hang — even
    # for 127.0.0.1, which Windows does not treat as <local>.
    host, port = split_server_host_port(url)
    connect_timeout = min(OFFLINE_CONNECT_TIMEOUT, max(0.2, float(timeout or OFFLINE_CONNECT_TIMEOUT)))
    where = f"{host}:{port}" if host else (url or "the AI server")
    if not tcp_reachable(host, port, connect_timeout):
        raise TimeoutError(f"AI server is not reachable at {where}")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read().decode("utf-8")
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace") if exc.fp else ""
        detail = body.strip().replace("\n", " ")[:180]
        raise RuntimeError(f"LM Studio HTTP {exc.code}" + (f": {detail}" if detail else "")) from exc
    if not raw.strip():
        return {}
    parsed = json.loads(raw)
    if not isinstance(parsed, dict):
        raise RuntimeError("LM Studio returned a non-object JSON payload")
    return parsed


def lm_studio_base_url(config: dict[str, Any] | None) -> str:
    config = config or {}
    try:
        url = active_lm_studio_url(config)
    except ValueError:
        url = str(config.get("lm_studio_url") or LOCAL_LM_STUDIO_URL)
    return url.rstrip("/")


def resolve_model(config: dict[str, Any]) -> str:
    configured = str(config.get("model") or "auto").strip()
    if configured and configured.lower() != "auto":
        return configured
    base = lm_studio_base_url(config)
    # Model discovery is a metadata call. Keep it much shorter than generation
    # so an offline server fails before the chat timeout (often 90s) starts.
    timeout = min(float(config.get("timeout_seconds") or 30), 3.0)
    api_root = base[:-3] if base.endswith("/v1") else base.rsplit("/", 1)[0]
    urls = [f"{api_root}/api/v0/models", f"{base}/models"]
    saw_listing = False
    last_error: Exception | None = None
    for index, url in enumerate(urls):
        try:
            payload = http_json(url, timeout=timeout, config=config)
        except Exception as exc:
            if is_offline_error(exc):
                raise RuntimeError(str(exc) or "AI server is not reachable") from exc
            last_error = exc
            continue
        saw_listing = True
        models = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(models, list):
            continue
        if index == 0:
            for item in models:
                if not isinstance(item, dict) or not item.get("id"):
                    continue
                if str(item.get("state") or "").lower() == "loaded" and str(item.get("type") or "") != "embedding":
                    return str(item["id"])
            continue
        for item in models:
            if isinstance(item, dict) and item.get("id"):
                return str(item["id"])
    if saw_listing:
        raise RuntimeError("LM Studio has no model loaded")
    if last_error is not None:
        raise RuntimeError(str(last_error) or type(last_error).__name__) from last_error
    raise RuntimeError("LM Studio has no model loaded")


def _completion_payload(config: dict[str, Any], model: str, messages: list[dict[str, str]], seed: int) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "temperature": float(config.get("temperature") or 0.7),
        "top_p": float(config.get("top_p") or 0.9),
        "max_tokens": int(config.get("max_tokens") or 220),
        "stream": False,
        "seed": seed,
        # LM Studio /v1/chat/completions: reasoning_effort "none" is the accepted
        # wire value that actually disables thinking. "off" is not valid here.
        "reasoning_effort": "none",
        "think": False,
        "chat_template_kwargs": {"enable_thinking": False},
    }
    if config.get("top_k") is not None:
        payload["top_k"] = int(config["top_k"])
    if config.get("min_p") is not None:
        payload["min_p"] = float(config["min_p"])
    if config.get("repeat_penalty") is not None:
        payload["repeat_penalty"] = float(config["repeat_penalty"])
    return payload


def _content_from_completion(response: dict[str, Any]) -> tuple[str, str, int, str | None]:
    choices = response.get("choices") if isinstance(response, dict) else None
    text = ""
    finish = None
    completion_tokens = 0
    if isinstance(choices, list) and choices and isinstance(choices[0], dict):
        finish = choices[0].get("finish_reason")
        message = choices[0].get("message") if isinstance(choices[0].get("message"), dict) else {}
        # Never use reasoning_content: that is the thought block.
        text = str((message or {}).get("content") or "")
    usage = response.get("usage") if isinstance(response.get("usage"), dict) else {}
    try:
        completion_tokens = int((usage or {}).get("completion_tokens") or 0)
    except (TypeError, ValueError):
        completion_tokens = 0
    return text, str(finish) if finish is not None else "", completion_tokens, None


def call_lm_studio(config: dict[str, Any], messages: list[dict[str, str]]) -> tuple[str, str, int]:
    base = lm_studio_base_url(config)
    timeout = float(config.get("timeout_seconds") or 90)
    model = resolve_model(config)
    started = time.perf_counter()
    last_error = "LM Studio returned an empty reply"
    used_model = model
    for attempt in range(2):
        seed = random.randint(1, 2_147_483_647)
        attempt_messages = list(messages)
        if attempt == 1:
            cue = NEXT_REPLY_CUE + " This is a retry — output the reply text only."
            if attempt_messages and attempt_messages[-1]["role"] == "user":
                if NEXT_REPLY_CUE in attempt_messages[-1]["content"]:
                    attempt_messages[-1] = {"role": "user", "content": cue}
                else:
                    attempt_messages.append({"role": "user", "content": cue})
            else:
                attempt_messages.append({"role": "user", "content": cue})
        payload = _completion_payload(config, model, attempt_messages, seed)
        try:
            response = http_json(f"{base}/chat/completions", payload, timeout=timeout, config=config)
        except Exception as exc:
            last_error = str(exc) or type(exc).__name__
            safe_log(f"LM Studio request failed attempt={attempt + 1}: {type(exc).__name__}: {last_error[:180]}")
            # Empty generations are worth one retry. A dead server is not:
            # a second 90s timeout is what made the app feel frozen.
            if is_offline_error(exc):
                break
            continue
        used_model = str(response.get("model") or model)
        text, finish, completion_tokens, _ = _content_from_completion(response)
        cleaned = clean_reply(text)
        if cleaned:
            latency_ms = int((time.perf_counter() - started) * 1000)
            if attempt:
                safe_log(f"LM Studio retry ok finish={finish or 'n/a'} completion_tokens={completion_tokens}")
            return cleaned, used_model, latency_ms
        last_error = f"empty reply finish={finish or 'n/a'} completion_tokens={completion_tokens}"
        safe_log(f"LM Studio {last_error} attempt={attempt + 1}")
    raise RuntimeError(last_error)


def read_json_text(raw: str | None) -> Any | None:
    if not raw or not raw.strip():
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None



def get_messages_input(account_id: str, fan_id: str, limit: int) -> dict[str, Any]:
    recipient: Any = fan_id
    try:
        recipient = int(str(fan_id).strip())
    except (TypeError, ValueError):
        recipient = fan_id
    return {
        "accountId": account_id,
        "recipientId": recipient,
        "limit": max(1, int(limit)),
        "preserveUnread": True,
    }


def get_messages_urls(account_id: str, fan_id: str, limit: int, base: str = SVC_ORIGIN) -> list[str]:
    """tRPC URL shapes used by OFManager for v2.messaging.chat.getMessages."""
    inner = get_messages_input(account_id, fan_id, limit)
    simple = urllib.parse.quote(json.dumps({"json": inner}, separators=(",", ":")), safe="")
    batch = urllib.parse.quote(json.dumps({"0": {"json": inner}}, separators=(",", ":")), safe="")
    root = base.rstrip("/") + GET_MESSAGES_PATH
    return [
        f"{root}?input={simple}",
        f"{root}?batch=1&input={batch}",
    ]


def forwarded_svc_headers(source: Any) -> dict[str, str]:
    """Copy auth/session and tRPC headers from a compose request. Never logs or writes them."""
    headers: dict[str, str] = {}
    raw = source
    if raw is not None and not hasattr(raw, "get") and hasattr(raw, "request"):
        raw = getattr(raw.request, "headers", None)
    if raw is None:
        return {"Accept": "application/json", "Accept-Encoding": "identity", REFRESH_HEADER: "1"}
    collected: dict[str, str] = {}
    items = None
    try:
        items = list(raw.items())
    except Exception:
        items = None
    if items:
        for key, value in items:
            if key is not None and value is not None and str(value) != "":
                collected[str(key)] = str(value)
    getter = getattr(raw, "get", None)
    if callable(getter):
        for name in FORWARD_HEADER_NAMES:
            try:
                value = getter(name)
            except Exception:
                value = None
            if value and not any(k.lower() == name for k in collected):
                collected[name] = str(value)
    for key, value in collected.items():
        lower = key.lower()
        if lower in HOP_BY_HOP_HEADERS:
            continue
        if lower in FORWARD_HEADER_NAMES or lower.startswith("x-") or lower.startswith("trpc-"):
            headers[key] = value
    headers["Accept"] = "application/json"
    headers["Accept-Encoding"] = "identity"
    headers[REFRESH_HEADER] = "1"
    return headers


def safe_error_message(exc: BaseException) -> str:
    """Status-safe error text for proxy.log: no cookies, tokens, or response bodies."""
    text = str(exc).strip().replace("\n", " ")
    text = re.sub(
        r"(?i)((?:cookie|authorization|bearer|token|set-cookie)\s*[:=]\s*)\S+(?:\s+\S+)*",
        r"\1<redacted>",
        text,
    )
    text = re.sub(r"https?://\S+", "<url>", text)
    detail = f"{type(exc).__name__}" + (f": {text}" if text else "")
    return detail[:180]


def _decode_http_body(data: bytes, encoding: str | None) -> tuple[bytes, str]:
    enc = (encoding or "identity").split(",")[0].strip().lower() or "identity"
    if not data:
        return data, enc
    if enc in {"identity", ""} and data[:2] == b"\x1f\x8b":
        enc = "gzip"
    try:
        if enc == "gzip":
            return gzip.decompress(data), enc
        if enc == "deflate":
            try:
                return zlib.decompress(data), enc
            except zlib.error:
                return zlib.decompress(data, -zlib.MAX_WBITS), enc
    except Exception as exc:
        raise RuntimeError(f"OFManager returned undecompressible body encoding={enc} bytes={len(data)}") from exc
    if enc in {"br", "brotli", "zstd"}:
        raise RuntimeError(f"OFManager returned non-JSON encoding={enc} bytes={len(data)}")
    return data, enc or "identity"


def svc_json_get(url: str, headers: dict[str, str] | None = None, timeout: float = GET_MESSAGES_TIMEOUT) -> Any:
    """GET JSON from OFManager, bypassing any proxy env to avoid looping through ourselves."""
    request = urllib.request.Request(url, method="GET")
    for key, value in (headers or {}).items():
        if not key or value is None:
            continue
        if key.lower() in HOP_BY_HOP_HEADERS:
            continue
        request.add_header(key, str(value))
    if not request.has_header(REFRESH_HEADER):
        request.add_header(REFRESH_HEADER, "1")
    # Prefer uncompressed JSON; urllib cannot decode brotli/zstd.
    request.add_header("Accept-Encoding", "identity")
    request.add_header("Accept", "application/json")
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    encoding = "identity"
    content_type = "unknown"
    data = b""
    try:
        with opener.open(request, timeout=timeout) as response:
            encoding = response.headers.get("Content-Encoding") or "identity"
            content_type = (response.headers.get("Content-Type") or "unknown").split(";")[0].strip() or "unknown"
            data = response.read() or b""
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"OFManager HTTP {exc.code}") from exc
    except TimeoutError as exc:
        raise RuntimeError("OFManager request timed out") from exc
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        raise RuntimeError(f"OFManager request failed: {type(reason).__name__}") from exc
    data, encoding = _decode_http_body(data, encoding)
    if not data.strip():
        return {}
    try:
        raw = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RuntimeError(
            f"OFManager returned non-JSON encoding={encoding} type={content_type} bytes={len(data)}"
        ) from exc
    try:
        return json.loads(raw)
    except json.JSONDecodeError as exc:
        raise RuntimeError(
            f"OFManager returned non-JSON encoding={encoding} type={content_type} bytes={len(data)}"
        ) from exc


def fetch_latest_messages(
    account_id: str,
    fan_id: str,
    headers: dict[str, str] | None = None,
    limit: int = 20,
    timeout: float = GET_MESSAGES_TIMEOUT,
    getter: Any = None,
) -> list[dict[str, Any]]:
    """Fetch the newest getMessages page using the compose request's auth headers."""
    fetch = getter or svc_json_get
    last_error: Exception | None = None
    for url in get_messages_urls(account_id, fan_id, limit):
        try:
            payload = fetch(url, headers=headers, timeout=timeout)
        except Exception as exc:  # noqa: BLE001 — fall through to the next URL shape
            last_error = exc
            continue
        messages = extract_messages(payload)
        if messages:
            return messages
    if last_error is not None:
        raise last_error
    return []


def extract_live_event(payload: Any) -> tuple[str | None, str | None, list[dict[str, Any]]]:
    """Best-effort account/fan ids + messages from a send/WS/sync payload."""
    account_id, fan_id = _collect_ids(payload)
    messages = _collect_live_messages(payload)
    return account_id, fan_id, messages


def _collect_ids(payload: Any) -> tuple[str | None, str | None]:
    if isinstance(payload, list):
        for item in payload:
            account_id, fan_id = _collect_ids(item)
            if account_id and fan_id:
                return account_id, fan_id
        return None, None
    if not isinstance(payload, dict):
        return None, None
    data = extract_trpc_payload(payload) or unwrap_trpc_data(payload) or payload
    if isinstance(data, dict):
        account_id, fan_id = input_ids(data)
        if account_id and fan_id:
            return account_id, fan_id
        # Some live events use fromUser/toUser plus accountId only.
        account_id = data.get("accountId", payload.get("accountId") if isinstance(payload, dict) else None)
        fan_id = data.get("fanId", data.get("recipientId", data.get("withUserId")))
        key = cache_key(account_id, fan_id)
        if key:
            account, fan = key.split(":", 1)
            return account, fan
        for key_name in ("json", "result", "data", "payload", "message", "input"):
            if key_name in data:
                account_id, fan_id = _collect_ids(data[key_name])
                if account_id and fan_id:
                    return account_id, fan_id
    return None, None


def _collect_live_messages(payload: Any, depth: int = 0) -> list[dict[str, Any]]:
    if depth > 6:
        return []
    found = extract_messages(payload)
    if found:
        return found
    if isinstance(payload, list):
        messages: list[dict[str, Any]] = []
        for item in payload:
            messages.extend(_collect_live_messages(item, depth + 1))
        return messages
    if not isinstance(payload, dict):
        return []
    messages = []
    for key in ("json", "result", "data", "payload", "message", "messages", "items"):
        if key in payload:
            messages.extend(_collect_live_messages(payload[key], depth + 1))
    return messages


class OFManagerLocalAI:
    def __init__(self) -> None:
        self.chats: dict[str, list[dict[str, Any]]] = {}
        self.recent_drafts: dict[str, list[str]] = {}
        self.chat_fetched_at: dict[str, float] = {}
        self._config: dict[str, Any] = load_config()
        self._config_mtime: float | None = None
        self.reload_config(force=True)
        safe_log("addon loaded")

    def reload_config(self, force: bool = False) -> dict[str, Any]:
        try:
            mtime = config_path().stat().st_mtime
        except OSError:
            mtime = None
        if force or mtime != self._config_mtime:
            self._config = load_config()
            self._config_mtime = mtime
        return self._config

    def remember_messages(self, account_id: str, fan_id: str, messages: list[dict[str, Any]]) -> None:
        key = cache_key(account_id, fan_id)
        if not key:
            return
        existing = self.chats.get(key, [])
        merged = sort_and_trim_messages(existing + messages, history_limit(self.reload_config()))
        self.chats[key] = merged

    def cached_history(self, account_id: str, fan_id: str) -> list[dict[str, Any]]:
        key = cache_key(account_id, fan_id)
        if not key:
            return []
        return sort_and_trim_messages(list(self.chats.get(key, [])), history_limit(self.reload_config()))

    def _mark_fetched(self, account_id: str, fan_id: str) -> None:
        key = cache_key(account_id, fan_id)
        if key:
            self.chat_fetched_at[key] = time.monotonic()

    def _recent_fetch_age_s(self, account_id: str, fan_id: str) -> float | None:
        key = cache_key(account_id, fan_id)
        if not key or key not in self.chat_fetched_at:
            return None
        return time.monotonic() - self.chat_fetched_at[key]

    def resolve_history(
        self,
        account_id: str,
        fan_id: str,
        auth_headers: dict[str, str] | None = None,
    ) -> list[dict[str, Any]]:
        """Return the newest trimmed history, refreshing from OFManager when auth headers are present."""
        config = self.reload_config()
        limit = history_limit(config)
        if auth_headers:
            age = self._recent_fetch_age_s(account_id, fan_id)
            if age is not None and age < FRESH_CACHE_SECONDS:
                history = self.cached_history(account_id, fan_id)
                if history:
                    safe_log(
                        f"compose refresh skipped count={len(history)} source=fresh-cache "
                        f"age_ms={int(age * 1000)} {history_role_summary(history, account_id, fan_id)}"
                    )
                    return history
            try:
                fetched = fetch_latest_messages(
                    account_id,
                    fan_id,
                    headers=auth_headers,
                    limit=max(limit, 20),
                    timeout=GET_MESSAGES_TIMEOUT,
                )
                if fetched:
                    self.remember_messages(account_id, fan_id, fetched)
                    self._mark_fetched(account_id, fan_id)
                    history = self.cached_history(account_id, fan_id)
                    safe_log(
                        f"compose refresh ok count={len(history)} source=fresh "
                        f"{history_role_summary(history, account_id, fan_id)}"
                    )
                    return history
                safe_log("compose refresh empty; using cache")
            except Exception as exc:
                safe_log(f"compose refresh failed: {safe_error_message(exc)}; using cache")
        return self.cached_history(account_id, fan_id)

    def generate_reply(
        self,
        account_id: str,
        fan_id: str,
        instruction: str | None,
        selling: bool,
        auth_headers: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        config = self.reload_config()
        history = self.resolve_history(account_id, fan_id, auth_headers=auth_headers)
        key = cache_key(account_id, fan_id)
        avoid = list(self.recent_drafts.get(key, [])) if key else []
        messages = build_chat_payload(
            history,
            account_id,
            fan_id,
            str(config.get("system_prompt") or ""),
            instruction,
            selling,
            avoid_replies=avoid,
        )
        text, model, latency_ms = call_lm_studio(config, messages)
        if key and text:
            drafts = [item for item in avoid if item != text]
            drafts.append(text)
            self.recent_drafts[key] = drafts[-5:]
        safe_log(
            f"LM Studio reply ok model_loaded={bool(model)} latency_ms={latency_ms} "
            f"history={len(history)} {history_role_summary(history, account_id, fan_id)} "
            f"prompt_last={messages[-1]['role'] if messages else 'n/a'}"
        )
        return format_compose_response(text, model, latency_ms)

    def request(self, flow: Any) -> None:
        if http is None or not _is_svc(flow):
            return
        path = flow.request.path.split("?", 1)[0]
        if path != COMPOSE_PATH or flow.request.method.upper() != "POST":
            return
        config = self.reload_config()
        if config.get("mode") != "always":
            return
        try:
            payload = read_json_text(flow.request.get_text()) or {}
            data = extract_trpc_payload(payload) or unwrap_trpc_data(payload)
            account_id, fan_id = input_ids(data)
            if not account_id or not fan_id:
                safe_log("compose always-mode skipped: missing ids")
                return
            body = self.generate_reply(
                account_id,
                fan_id,
                data.get("instruction"),
                bool(data.get("selling")),
                auth_headers=forwarded_svc_headers(flow),
            )
            flow.response = http.Response.make(
                200,
                json.dumps(body, ensure_ascii=False).encode("utf-8"),
                {"Content-Type": "application/json"},
            )
            safe_log("compose served locally (always mode)")
        except Exception as exc:
            detail = str(exc)[:200]
            safe_log(f"compose always-mode failed: {type(exc).__name__}: {detail}")
            user_text, why = compose_failure_copy(config, exc)
            body = format_compose_response(
                user_text,
                "local-error",
                0,
                why=why,
            )
            flow.response = http.Response.make(
                200,
                json.dumps(body, ensure_ascii=False).encode("utf-8"),
                {"Content-Type": "application/json"},
            )

    def response(self, flow: Any) -> None:
        if http is None or not _is_svc(flow) or flow.response is None:
            return
        path = flow.request.path.split("?", 1)[0]
        method = flow.request.method.upper()
        if path == GET_MESSAGES_PATH and method == "GET":
            self._cache_get_messages(flow)
            return
        if path in {SEND_MESSAGE_PATH, RECORD_OUTGOING_PATH} and method == "POST":
            self._cache_mutation_messages(flow, source="sendMessage" if path == SEND_MESSAGE_PATH else "recordOutgoing")
            return
        if path == COMPOSE_PATH and method == "POST":
            self._maybe_fallback_compose(flow)

    def websocket_message(self, flow: Any) -> None:
        if not _is_svc(flow):
            return
        try:
            messages = getattr(getattr(flow, "websocket", None), "messages", None)
            if not messages:
                return
            frame = messages[-1]
            raw = getattr(frame, "content", None)
            if isinstance(raw, bytes):
                raw = raw.decode("utf-8", errors="replace")
            payload = read_json_text(raw) if isinstance(raw, str) else raw
            if payload is None:
                return
            account_id, fan_id, items = extract_live_event(payload)
            if account_id and fan_id and items:
                self.remember_messages(account_id, fan_id, items)
                safe_log(f"cached websocket messages count={len(self.cached_history(account_id, fan_id))}")
        except Exception as exc:
            safe_log(f"websocket cache skipped: {type(exc).__name__}")

    def _cache_get_messages(self, flow: Any) -> None:
        if flow.response.status_code != 200:
            return
        try:
            query = urllib.parse.parse_qs(urllib.parse.urlparse(flow.request.url).query)
            raw_input = query.get("input", [None])[0]
            ids = parse_trpc_input(raw_input)
            account_id, fan_id = input_ids(ids)
            payload = read_json_text(flow.response.get_text())
            messages = extract_messages(payload) if payload is not None else []
            if account_id and fan_id and messages:
                self.remember_messages(account_id, fan_id, messages)
                self._mark_fetched(account_id, fan_id)
                history = self.cached_history(account_id, fan_id)
                safe_log(
                    f"cached getMessages count={len(history)} "
                    f"{history_role_summary(history, account_id, fan_id)}"
                )
        except Exception as exc:
            safe_log(f"getMessages cache skipped: {type(exc).__name__}")

    def _cache_mutation_messages(self, flow: Any, source: str = "sendMessage") -> None:
        if getattr(flow.response, "status_code", 0) != 200:
            return
        try:
            request_payload = read_json_text(flow.request.get_text()) or {}
            account_id, fan_id = extract_live_event(request_payload)[:2]
            if not account_id or not fan_id:
                ids = extract_trpc_payload(request_payload) or unwrap_trpc_data(request_payload)
                account_id, fan_id = input_ids(ids)
            payload = read_json_text(flow.response.get_text())
            messages = extract_messages(payload) if payload is not None else []
            if not messages:
                _, _, messages = extract_live_event(payload)
            outgoing = source in {"sendMessage", "recordOutgoing"}
            messages = [
                normalize_message(item, account_id, fan_id, outgoing=outgoing)
                for item in messages
            ]
            if account_id and fan_id and messages:
                self.remember_messages(account_id, fan_id, messages)
                history = self.cached_history(account_id, fan_id)
                safe_log(
                    f"cached {source} count={len(history)} "
                    f"{history_role_summary(history, account_id, fan_id)}"
                )
        except Exception as exc:
            safe_log(f"{source} cache skipped: {type(exc).__name__}")

    def _maybe_fallback_compose(self, flow: Any) -> None:
        config = self.reload_config()
        if config.get("mode") == "always":
            return
        try:
            raw = flow.response.get_text()
            payload = read_json_text(raw)
            remote_status = flow.response.status_code
            if not should_use_fallback(remote_status, payload):
                safe_log(f"compose kept remote status={remote_status}")
                return
            request_payload = read_json_text(flow.request.get_text()) or {}
            data = extract_trpc_payload(request_payload) or unwrap_trpc_data(request_payload)
            account_id, fan_id = input_ids(data)
            if not account_id or not fan_id:
                safe_log("compose fallback skipped: missing ids")
                return
            body = self.generate_reply(
                account_id,
                fan_id,
                data.get("instruction"),
                bool(data.get("selling")),
                auth_headers=forwarded_svc_headers(flow),
            )
            _set_json_response(flow, 200, body)
            safe_log(f"compose replaced with LM Studio (remote status={remote_status})")
        except Exception as exc:
            safe_log(f"compose fallback failed: {type(exc).__name__}: {str(exc)[:200]}")


def _is_svc(flow: Any) -> bool:
    host = (flow.request.pretty_host or flow.request.host or "").lower()
    return host == SVC_HOST or host.endswith("." + SVC_HOST)


def _set_json_response(flow: Any, status_code: int, body: dict[str, Any]) -> None:
    flow.response.status_code = status_code
    flow.response.reason = "OK"
    headers = flow.response.headers
    headers["content-type"] = "application/json"
    for name in ("content-encoding", "content-length", "transfer-encoding"):
        if name in headers:
            del headers[name]
    flow.response.set_text(json.dumps(body, ensure_ascii=False))


addons = [OFManagerLocalAI()]
