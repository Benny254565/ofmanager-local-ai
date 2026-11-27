# OFManager Local AI

A small Windows helper that routes [OFManager](https://ofmanager.com)'s AI compose button through your own OpenAI-compatible server — typically [LM Studio](https://lmstudio.ai) on this PC, or a remote box reached over LAN or an `https://` Cloudflare Tunnel.

It does **not** change the Windows system proxy. Only OFManager is launched with `--proxy-server=http://127.0.0.1:8899`.

## Features

- On/off toggle for a local mitmproxy that only intercepts `svc.ofmanager.com`
- **Always** (every AI reply comes from your server) or **Fallback** (use OFManager's AI unless it fails, returns nothing, or refuses)
- **Local PC** (`127.0.0.1:1234`) or **Remote Server** (`http://192.168.1.x:1234` or `https://your-tunnel.example.com`)
- Optional Bearer token and Cloudflare Access client ID/secret for a protected tunnel
- Chat history is stripped of HTML (`<p>`, `<br>`, entities) before it is sent to the model; replies are returned as plain text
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

1. Copy the whole `OFManagerLocalAI` folder to the PC (keep `_internal` next to the exe).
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

## Build a standalone Windows app

On a Windows PC that already has Python 3.12 and mitmproxy installed:

```powershell
.\build_exe.ps1
```

The app is written to `release\OFManagerLocalAI\OFManagerLocalAI.exe` (the `_internal` folder must travel with it).

## Privacy

`proxy.log` only records safe status lines (mode, counts, latency, errors). Do not commit your live `config.json` if it contains a prompt, tokens, or server URLs you want to keep private.

## License

Use and modify freely for your own OFManager setup. You are responsible for how you use it and for keeping any credentials safe.
