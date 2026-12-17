dccbot
========

![CI](https://github.com/luni/dccbot/actions/workflows/check.yml/badge.svg)
![Python](https://img.shields.io/badge/python-3.13%2B-blue)
![License](https://img.shields.io/badge/license-MIT-green.svg)

An IRC XDCC download bot written in python with aiohttp and [irc.py](https://github.com/jaraco/irc).

Features
--------

* join channels (auto-join on connect, with `also_join` cascades)
* send messages to channels or users
* NickServ authentication
* random nickname generation
* TLS/SSL server connections (with optional certificate verification bypass)
* DCC file transfer support (SEND / RESUME / SSEND)
* SSL DCC (SSEND) support
* passive DCC (incoming connections) with configurable listen IP and port range
* MIME type filtering for received files
* file size limits
* private IP filtering for DCC transfers (peers may advertise IPs or hostnames; hostnames are resolved and checked too)
* transfer cancellation via API
* per-bot send queue throttling `xdcc send` requests to the same bot; numeric `xdcc send`/`xdcc batch` ranges (e.g. `xdcc batch 1-5`) are expanded into individual queued sends, so range requests also work on bots without batch support
* auto-disconnect from idle servers and channels
* automatic reconnect with exponential backoff when the IRC connection drops while work is pending; channels are rejoined and queued sends resume (`reconnect_max_attempts`)
* MD5 verification of completed transfers
* incomplete file suffix support (auto-renamed on completion)
* automatic recursive extraction of downloaded archives (`tar`/`zip`/`rar`/`7z`), deferred until after the MD5 check when one is announced
* runtime nickname changes via `/nick` (websocket command) or `POST /nick`

Installation
------------

### From source

```bash
git clone https://github.com/luni/dccbot.git
cd dccbot
uv sync
cp config.json.sample config.json
# edit config.json, then:
uv run python bot.py
```

### From a release

Each release ships a wheel and a source distribution on the
[releases page](https://github.com/luni/dccbot/releases):

```bash
uv tool install ./dccbot-0.6.0-py3-none-any.whl   # or: pipx install / pip install
dccbot --config /path/to/config.json
```

### Running as a systemd user service

Copy `dccbot.service` to `~/.config/systemd/user/`, adjust the paths in
`ExecStart` to your install, then:

```bash
systemctl --user daemon-reload
systemctl --user enable --now dccbot
# optional: keep it running after logout
loginctl enable-linger "$USER"
```

Usage
-----

### Configuration

The bot can be configured by creating a `config.json` file in the current working
directory. The configuration file should contain a json object with the following
keys:

* `servers`: a dictionary of servers the bot can connect to, keyed by server address. Each server is an
    object with the following keys:
  * `nick`: the nickname to use when connecting to the server, default: dccbot
  * `nickserv_password`: the password to use when connecting to the server, optional
  * `use_tls`: a boolean indicating whether to use tls when connecting to the
        server
  * `verify_ssl`: a boolean indicating whether to verify the server ssl certificate
  * `allow_self_signed`: a boolean indicating whether to accept a self-signed
        server certificate when normal verification fails. The certificate must
        be self-issued, correctly self-signed, and within its validity period;
        the hostname is not checked because self-signed network certs often use
        a node name different from the round-robin server address (default:
        false). Ignored when `verify_ssl` is false.
  * `random_nick`: a boolean indicating whether to use a random nickname when
        connecting to the server
  * `port`: the port to connect to, default: 6667
  * `channels`: a list of channels to join when connecting to the server, optional
  * `also_join`: a dictionary of channels to join if the specific channel is joined
  * `rewrite_to_ssend`: a list of channels to rewrite xdcc send to ssend for users in this channels
* `default_server_config`: same as `servers`, used if the server connected to is not in `servers`
* `default_download_path`: the directory where the bot should download files
* `allowed_mimetypes`: a list of mimetypes the bot should allow to be sent
    over dcc
* `max_file_size`: the maximum size of a file to be sent over dcc
* `channel_idle_timeout`: the number of seconds a channel can be idle before
    the bot will part the channel
* `server_idle_timeout`: the number of seconds a server can be idle before
    the bot will disconnect from the server
* `resume_timeout`: the number of seconds to wait for a resume response from the bot
    before aborting the transfer
* `transfer_list_timeout`: the number of seconds after a finished/aborted transfer is removed
    from the transfer list in /info response
* `reconnect_max_attempts`: how many times the bot retries connecting after the
    IRC connection drops while work is still pending, with exponential backoff
    between attempts (default: 5). Set to 0 to disable reconnecting. This option
    can also be set per-server. The budget and the backoff are cumulative across
    drops and only reset once the bot has fully registered again, so a network
    that accepts the connection and immediately rejects it (a G-Line) is logged
    with its reason instead of being retried forever.
* `auto_md5sum`: a boolean indicating to verify the md5sum of the file if
    the bot sends the md5sum as message on start of transfer or after successful transfer
* `incomplete_suffix`: a string that is appended to the filename while downloading.
    If file was transferred successfully this suffix is removed.
* `auto_extract`: a boolean indicating to automatically extract downloaded archives
    (`tar`, `.tar.gz`, `.tar.bz2`, `.tar.xz`, `zip`, `rar`, `7z`) after a transfer
    completes. Archives contained inside an extracted archive are extracted
    recursively (default: false). RAR support additionally requires an external
    tool on `PATH` (`unrar`, `unar`, `bsdtar` or `7z`) used by the `rarfile`
    package; `7z` archives are handled by the bundled `py7zr` library.
* `auto_extract_formats`: a list of archive formats to unpack, any of
    `tar`, `zip`, `rar`, `7z` (default: all of them).
* `auto_extract_delete_archives`: a boolean indicating to delete archive files
    (including all volumes of a multi-part rar set) after successful extraction
    (default: false). When a pack announces an MD5 checksum, extraction is
    deferred until after the hash check so the archive is never deleted before
    it has been hashed.
* `auto_extract_flatten`: a boolean indicating to extract all files directly
    into the download directory instead of keeping the archive's directory
    structure, SABnzbd-style flat unpack (default: true). Nested archives are
    extracted to the root as well; name collisions get a numeric suffix.
* `auto_extract_max_depth`: the maximum recursion depth for nested archives
    (default: 3).
* `ssend_map`: a dictionary of users which support ssend (secure send). `xdcc send` command is
    replaced with `xdcc ssend` for these users. This tells the XDCC bot to use TLS-wrapped DCC (SDCC).
* `rewrite_to_ssend`: a list of channels where `xdcc send` is rewritten to `xdcc ssend`.
* `allow_private_ips`: a boolean indicating whether to allow private/reserved IPs
    in DCC SEND offers (default: false). Peer addresses may be numeric IPs or
    hostnames; hostnames are resolved via DNS and the offer is rejected if any
    resolved address is private.
* `passive_dcc`: A boolean indicating whether to accept passive DCC transfers (where the peer sends `port=0` and a token, and the bot listens for an incoming connection). This option can also be set per-server.
* `passive_dcc_listen_ip`: The reachable IP address to bind and advertise the passive DCC listener on. If omitted, it defaults to the hostname's IP. `0.0.0.0` is treated as unset. This option can also be set per-server.
* `passive_dcc_port_range`: A list of two integers `[min_port, max_port]` defining the port range to try binding the listener to. If omitted, the OS assigns a port. This option can also be set per-server.
* `passive_dcc_timeout`: The number of seconds to wait for the peer to connect to the passive listener before aborting (default: 60). This option can also be set per-server.
* `send_queue_delay`: The minimum number of seconds between two queued `xdcc send` requests to the same bot (default: 15). This option can also be set per-server.
* `send_queue_cooldown`: The number of seconds the bot must go without an active transfer (after `send_queue_delay`) before the next queued `xdcc send` to it goes out; a transfer starting in the meantime, e.g. the next file of an `xdcc batch`, restarts it (default: 5). This option can also be set per-server.
* `send_queue_max_wait`: The maximum number of seconds an active transfer may go without any progress before the queue moves on to the next item anyway, so a stuck transfer cannot stall the queue (default: 300). This option can also be set per-server.
* `send_queue_max_concurrent`: The maximum number of queue-triggered transfers allowed to run at the same time across all bots and servers (default: 0, meaning unlimited). Global only; sends to the same bot are always serialized per target regardless.
* `dcc_ssl_cert`: Optional path to a PEM certificate file for SDCC (SSEND). If provided, `dcc_ssl_key` must also be set.
* `dcc_ssl_key`: Optional path to the PEM private key for `dcc_ssl_cert`. If either is omitted, a self-signed certificate is generated and cached in `~/.local/share/dccbot/`.
* `http`: a dictionary with the following keys:
  * `socket`: the path to the socket to use for the http server (instead of host and port)
  * `port`: the port to bind the http server to, default: 8080
  * `host`: the host to bind the http server to, default: localhost
  * `auth_token`: optional Bearer token protecting the HTTP API and WebSocket; omit or set to `null` to keep authentication disabled
  * legacy keys `bind_addr` and `bind_port` are still accepted for compatibility

### API

The bot can be controlled using a simple web interface. The web interface is
available at `http://localhost:8080/` by default.

#### Optional authentication

Set `http.auth_token` to a long random string to require authentication for API data and control endpoints. If the option is omitted or `null`, authentication remains disabled for backwards compatibility. Use a strong random value, for example `openssl rand -hex 32`.

HTTP clients must send `Authorization: Bearer <token>`. The built-in web UI asks for the token when needed and stores it in browser `localStorage`. WebSocket clients can either send the Bearer header during the handshake or send `{"type":"auth","token":"..."}` as their first WebSocket message. The userscript exposes the token through the **Set API Token** menu command.

Static UI assets remain accessible so the browser can load the authentication controls. For additional protection, bind to `127.0.0.1` or place the service behind an authenticated reverse proxy.

* `POST /join`: join a channel
* `POST /part`: part a channel
* `POST /nick`: change the bot's nickname on a server
* `POST /msg`: send a message to a channel or user (queued per target, see `send_queue_*`)
* `POST /cancel`: cancel a running transfer
* `POST /shutdown`: shutdown the bot
* `GET /info`: get information about the current status of the bot (networks, current transfers, finished transfers, pending send queues)
* `GET /events?since=<seq>&timeout=<seconds>&boot=<id>`: buffered broadcast events (log entries, transfer/queue snapshots - same payloads as `/ws`; long polling - waits up to `timeout` seconds, default 30/max 60; `since=0` includes current state snapshots; a mismatched `boot` resyncs the cursor)
* `GET /events/stream?since=<seq>&boot=<id>`: same events as a single held NDJSON stream - one line per event, first line is a boot frame, replayed events carry `replay: true`; the server ends the response after 120s, reconnect with your cursor
* `GET /ws`: WebSocket endpoint for live transfer/queue updates and log streaming
* `GET /swagger`: interactive OpenAPI/Swagger UI documentation
* `GET /static/`: static web assets (unified web UI)

### Additional browser features

* `/`: unified web UI with current transfers, live log output, and websocket command input.

![DCCBot Web Interface](assets/dccbot-interface.png)

### WebSocket command help

In the browser command input, use:

* `/help` to show all websocket commands and signatures
* `/help <command>` to show usage and an example for a single command

Supported websocket commands:

* `/help [command]`
* `/join <server> <channel> [<channel> ...]`
* `/part <server> <channel> [<channel> ...]`
* `/msg <server> <target> <message>`
* `/msgjoin <server> <channel> <target> <message>`
* `/info`
* `/queue`
* `/cancelqueue <server> <target> [index-or-message]`
* `/nick <server> <newnick>`

### Browser Userscript for Easy Downloads

A Violentmonkey userscript is provided to add download buttons to popular XDCC search websites, making it easy to send download commands directly to your DCCBot.

![XDCC Search with Download Buttons](assets/xdcc-search.png)

#### Supported Websites

* XDCC.eu
* NIBL
* xdcc.rocks
* xdcc.animk.info
* xdcc-search.com
* xdcc.info
* skullxdcc.com
* xdccsearch.com

#### Installation

1. Install the [Violentmonkey](https://violentmonkey.github.io/get-it/) extension for your browser (open source and available for Chrome, Firefox, and other Chromium-based browsers)
2. Click the following link to install the script: [Install Script](https://luni.github.io/dccbot/userscript/add-dccbot-btn.js)

#### Configuration

1. After installation, click on the Violentmonkey extension icon
2. Open the installed `add-dccbot-btn` script's menu and choose "Set API Endpoint"
3. Enter your DCCBot API endpoint (e.g., `http://localhost:8080`)

#### Usage

* On supported sites (XDCC.eu, NIBL, xdcc.info, etc.), you'll see a "Down" button next to each search result
* Click the button to automatically send the download command to your DCCBot
* For NIBL, you can also select multiple items and use the "Download selected" button to batch download

#### Features

* One-click downloads from supported websites

* Batch download support on NIBL
* Customizable API endpoint
* Lightweight and fast

### Developer / Testing

The repository includes a full local development and testing setup:

* **Makefile targets**: `make test`, `make test-integration`, `make irc-up`, `make irc-down`, `make mutation`, `make validate` (format + lint + complexity + security + type-check + vulture)
* **Docker Compose**: `docker compose up -d ircd` starts a local InspIRCd test server for integration tests; `make irc-up` additionally starts the iroffer XDCC bot and a toxiproxy sidecar for network fault-injection tests
* **Mutation testing**: `make mutation` runs mutmut against `dccbot/` (nightly in CI via `.github/workflows/mutation.yml`, results uploaded as an artifact)
* **Fault injection / negative paths**: `tests/unit/test_fault_injection.py` and `tests/unit/test_negative_paths.py` cover injected filesystem/network/queue failures and malformed inputs; `tests/integration/test_fault_injection.py` injects real network faults (latency, resets, truncation, throttling) via toxiproxy
* **Dependabot**: configured for pip (weekly) and GitHub Actions (monthly)

### Contributions & Thanks

Contributions are welcome — open an issue or pull request on GitHub. Please make sure `make validate` and the test suite pass before submitting a PR.

Thanks to everyone who has contributed to DCCBot:

* **Vincent Schoonenburg** ([@arkancrow](https://github.com/arkancrow)) — per-bot send queue for `xdcc send` requests (PR #36)
