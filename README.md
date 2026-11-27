# OFManager Local AI

A small Windows helper that routes [OFManager](https://ofmanager.com)'s AI compose button through your own OpenAI-compatible server — typically [LM Studio](https://lmstudio.ai) on this PC, or a remote box reached over LAN or an `https://` Cloudflare Tunnel.

It does **not** change the Windows system proxy. Only OFManager is launched with `--proxy-server=http://127.0.0.1:8899`.

## Features

- On/off toggle for a local mitmproxy that only intercepts `svc.ofmanager.com`
- **Always** (every AI reply comes from your server) or **Fallback** (use OFManager's AI unless it fails, returns nothing, or refuses)
- **Local PC** (`127.0.0.1:1234`) or **Remote Server** (`http://192.168.1.x:1234` or `https://your-tunnel.example.com`)
- Optional Bearer token and Cloudflare Access client ID/secret for a protected tunnel
- Chat history is stripped of HTML (`<p>`, `<br>`, entities) before it is sent to the model; replies are returned as plain text
- Each AI compose click refreshes the latest chat messages from OFManager (with a short timeout, then falls back to the in-memory cache) so mid-conversation fan replies are not missed
- Thinking/reasoning is disabled automatically; empty "refresh" replies are retried
- Closing the app window turns the proxy off and relaunches OFManager normally (without the proxy). If the proxy is already off, OFManager is left as-is.
- Packaged Windows app can run on another PC without Python on PATH
- The addon never writes fan message text, cookies, or auth tokens to disk

## Requirements

- Windows 11 (or 10)
- OFManager desktop app
- An OpenAI-compatible chat server with a model loaded, e.g. LM Studio on port 1234
- For the source/script version: Python 3.12+ and [mitmproxy](https://mitmproxy.org) (the official Windows install at `C:\Program Files\mitmproxy` works)

## Quick start (packaged app)

1. Copy the whole `OFManagerLocalAI` folder to the PC (keep `_internal` next to the exe), or unzip a build from [Releases](https://github.com/Benny254565/ofmanager-local-ai/releases).
2. Start your AI server and load a model.
3. Run `OFManagerLocalAI.exe`.
4. Choose **Local PC** or **Remote Server**, then press **Turn ON**.
5. The first time, Windows may ask you to trust a mitmproxy certificate for this user account — accept it so OFManager can use the proxy.
6. Use the AI button in OFManager as usual. Press **Turn OFF** when you are done (this restarts OFManager without the proxy).

Settings are saved in `%APPDATA%\OFManagerLocalAI\config.json`. For a portable/USB copy, place a `config.json` next to the exe (or a file named `portable`) and settings will stay in that folder.

Switching Local/Remote takes effect on the next AI reply and does not restart OFManager.

## Quick start (from source)

```powershell
# Install mitmproxy (official Windows build) if you do not already have it.
# Then:
py -3 toggle_proxy.py
# or
.\ "OFManager Local AI.bat"
```

CLI:

```text
py -3 toggle_proxy.py on
py -3 toggle_proxy.py off
py -3 toggle_proxy.py status
py -3 toggle_proxy.py mode always
py -3 toggle_proxy.py mode fallback
py -3 toggle_proxy.py server local
py -3 toggle_proxy.py server 192.168.1.50:1234
py -3 toggle_proxy.py server https://your-tunnel.example.com
```

Copy `config.example.json` to `config.json` and edit `system_prompt` to match the creator's voice.

## Configuring `config.json`

Settings live in a JSON file named `config.json`. You can edit it in any text editor (the app and CLI also update the common keys). The addon reloads the file automatically, so most edits apply on the **next AI reply** without restarting. Changes to `proxy_host` or `proxy_port` need **Turn OFF** and then **Turn ON**.

### Where the file lives

- **Packaged app (default):** `%APPDATA%\OFManagerLocalAI\config.json`. Created on first run from the bundled `config.default.json`.
- **Portable packaged app:** next to `OFManagerLocalAI.exe`, if you place a `config.json` there or add an empty file named `portable`.
- **Running from source:** next to `toggle_proxy.py`. If you do not have one yet, copy `config.example.json` to `config.json`.

Do not commit your live `config.json` if it contains a private prompt, API tokens, or server URLs you want to keep private.

### What each key does

| Key | What it does |
| --- | --- |
| `mode` | `"always"` sends every AI compose request to your server. `"fallback"` uses OFManager's AI unless it fails, returns nothing, or refuses. |
| `server_mode` | `"local"` talks to LM Studio on this PC at `http://127.0.0.1:1234/v1`. `"remote"` uses `remote_server_url`. |
| `lm_studio_url` | Kept in sync with the active server. In local mode the app always uses `http://127.0.0.1:1234/v1`. |
| `remote_server_url` | OpenAI-compatible server for remote mode. Accepts `192.168.1.50:1234`, `http://host:1234`, or `https://your-tunnel.example.com`. A `/v1` suffix is added if missing. |
| `api_key` | Optional Bearer token. A bare value is sent as `Authorization: Bearer ...`. A value that already starts with `Bearer ` is sent as-is. |
| `cf_access_client_id` | Optional Cloudflare Access service-token id (`CF-Access-Client-Id`). |
| `cf_access_client_secret` | Optional Cloudflare Access service-token secret (`CF-Access-Client-Secret`). |
| `api_headers` | Optional extra HTTP headers as a JSON object, for example `{ "X-Custom-Header": "value" }`. |
| `model` | Model id to request, or `"auto"` to use the model currently loaded on the server. |
| `temperature` | Sampling temperature (default `0.7`). Higher is more varied; lower is more consistent. |
| `top_p` | Nucleus sampling (default `0.9`). |
| `top_k` | Top-k sampling (default `64`). |
| `min_p` | Minimum probability floor (default `0.05`). |
| `repeat_penalty` | Penalty for repeated tokens (default `1.1`). |
| `max_tokens` | Maximum tokens in one reply (default `220`). Keep this modest for short chat messages. |
| `timeout_seconds` | How long to wait for the model (default `90`). |
| `max_history` | How many prior chat turns to send to the model (default `40`). |
| `proxy_host` / `proxy_port` | Local mitmproxy listen address (default `127.0.0.1` / `8899`). OFManager is launched with `--proxy-server=http://127.0.0.1:8899`. |
| `system_prompt` | Instructions that define the creator's voice, style, and rules (see below). |

Optional advanced keys: set `ofmanager_exe` if OFManager is not installed in the default location, or `mitmdump_exe` to point at a specific `mitmdump.exe`.

### Customizing `system_prompt`

`system_prompt` is the main way to match a creator's voice. Edit the string in `config.json` (keep it valid JSON: use `\n` for line breaks, and `\"` around quotes). A good prompt usually includes:

- **Role and person:** write in the first person as the creator in a private chat.
- **Tone:** confident, playful, formal, dry, and so on, plus any spelling or emoji habits.
- **Shape of a reply:** one short ready-to-send message, plain text only, no HTML, hashtags, or labels.
- **Hard rules:** do not invent prices or promises that are not already in the chat; everyone mentioned is a consenting adult (18+).
- **Optional examples:** a few sample replies in the creator's voice help the model stay consistent.

`config.example.json` and `config.default.json` include a complete starting prompt you can copy and rewrite.

### Pointing at a local or remote server

Use **Local PC** in the app (or `"server_mode": "local"`) when LM Studio is running on the same computer, with a model loaded on port 1234.

For another machine on your LAN, or a Cloudflare Tunnel, switch to **Remote Server** and set the address in the app, or set:

```json
"server_mode": "remote",
"remote_server_url": "http://192.168.1.50:1234/v1"
```

If the tunnel is protected by Cloudflare Access, fill in `cf_access_client_id` and `cf_access_client_secret`. If the server expects a key, set `api_key`.

## Build a standalone Windows app

On a Windows PC with Python 3.12+:

```powershell
.\build_exe.ps1
```

The script uses the official mitmproxy install at `C:\Program Files\mitmproxy` when present, or downloads the official Windows build if it is not installed (for example on GitHub Actions).

The app is written to `release\OFManagerLocalAI\OFManagerLocalAI.exe` (the `_internal` folder must travel with it). Windows x64 builds are also published on the [Releases](https://github.com/Benny254565/ofmanager-local-ai/releases) page.

## Privacy

`proxy.log` only records safe status lines (mode, counts, latency, errors). Do not commit your live `config.json` if it contains a prompt, tokens, or server URLs you want to keep private.

## License

Use and modify freely for your own OFManager setup. You are responsible for how you use it and for keeping any credentials safe.
