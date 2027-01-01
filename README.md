# pysaka

[![PyPI version](https://badge.fury.io/py/pysaka.svg)](https://badge.fury.io/py/pysaka)
[![Python versions](https://img.shields.io/pypi/pyversions/pysaka.svg)](https://pypi.org/project/pysaka/)
[![Build Status](https://github.com/xebjhm/pysaka/actions/workflows/test.yml/badge.svg)](https://github.com/xebjhm/pysaka/actions)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

Unofficial async Python client for the Nogizaka46, Sakurazaka46, Hinatazaka46 and Yodel message services, and for
the three groups' official blogs.

It signs in through a browser window, keeps the session alive, reads messages, and can keep a local backup up to
date. Two programs are built on it: [SakaDesk](https://github.com/xebjhm/SakaDesk), a Windows app, and
[saka-cli](https://github.com/xebjhm/saka-cli), a command-line backup tool.

## Disclaimer & Warnings

> [!CAUTION]
> **Use at your own risk.** Accessing the API via unauthorized means may violate the Terms of Service of the respective platforms. This library is for educational purposes only.

### 規約 / Terms of Service Ref.

Users must agree to the official Terms of Service of the respective platforms. The following are excerpts from the official terms (as of writing):

- [Nogizaka46 Message App Terms](https://contact.nogizaka46.com/s/n46app/page/app_terms)
- [Sakurazaka46 Message App Terms](https://sakurazaka46.com/s/s46app/page/app_terms)
- [Hinatazaka46 Message App Terms](https://www.hinatazaka46.com/s/h46app/page/app_terms)

**第3条（知的財産権）/ Article 3 (Intellectual Property)**
> 3. 当社が別に定める場合を除き、お客様が本コンテンツを複製、翻案、頒布、公衆送信等することは禁止します。

**第8条（禁止事項）/ Article 8 (Prohibited Acts)**
> (11) 当社または第三者の情報、データおよびソフトウェアを修正、改変、改ざん、リバースエンジニアリング、逆コンパイル、逆アッセンブルまたは消去等する行為

> (16) 当社が指定するアクセス方法以外の手段で本サービスにアクセスし、またはアクセスを試みる行為

> (17) 自動化された手段（クローラおよび類似の技術を含む）を用いて本サービスにアクセスし、またはアクセスを試みる行為

## Features

- **Browser sign-in** through Playwright. The user signs in on the service's own page.
- **Token refresh**, including a silent refresh from a saved browser profile.
- **Secure storage** of the sign-in in the operating system's keyring.
- **Backup with `SyncManager`**: messages, media, sent letters and profile images in a folder. A later sync goes on
  where the last one stopped and asks again for media that is missing.
- **Rate limits**: optional pacing of timeline requests, and `RateLimitedError` when the service asks for a pause.
- **Blog scrapers** for the three groups' official blogs. No sign-in needed.
- **Failures are reported**: most calls raise an error when a request is refused or fails, instead of returning an
  empty result. The [API reference](docs/API.md) says what each call does.
- **Typed**: ships a PEP 561 `py.typed` marker.

pysaka is in beta. Before 1.0, a minor version can contain breaking changes; the [changelog](CHANGELOG.md) marks them
**Breaking** and says how to migrate. Pin a version range such as `pysaka>=0.5.0,<0.6`.

## Installation

Python 3.9 or later.

```bash
uv add pysaka
```

The sign-in needs a browser and a desktop session. Either use an installed Google Chrome or Edge by passing
`channel="chrome"` or `channel="msedge"` to `BrowserAuth.login`, or install Playwright's Chromium once. pysaka looks
for it inside the Playwright package, so set the variable for the install too:

```bash
PLAYWRIGHT_BROWSERS_PATH=0 uv run playwright install chromium
```

On a server or in CI without a secure keyring, add the optional extra for the plaintext credential fallback. It
stores the sign-in unencrypted:

```bash
uv add "pysaka[headless]"
# then set PYSAKA_ALLOW_PLAINTEXT_KEYRING=1 to actually allow it
```

## Quick Start

### 1. Sign in

`BrowserAuth.login` opens a browser window and waits for the user to sign in. Store the result, so that it is
needed only once.

```python
import asyncio

from pysaka import BrowserAuth, Group, get_auth_dir
from pysaka.credentials import get_token_manager


async def sign_in(group: Group) -> bool:
    creds = await BrowserAuth.login(
        group,
        channel="chrome",
        user_data_dir=str(get_auth_dir() / group.value),  # lets a later refresh reuse this session
    )
    if creds is None:
        return False
    get_token_manager().save_session(
        group.value, creds["access_token"], creds["refresh_token"], creds["cookies"]
    )
    return True


asyncio.run(sign_in(Group.NOGIZAKA46))
```

### 2. Read data

```python
import asyncio

import aiohttp

from pysaka import Client, Group, get_auth_dir


async def main() -> None:
    group = Group.NOGIZAKA46
    client = Client(group, use_token_storage=True, auth_dir=get_auth_dir() / group.value)

    async with aiohttp.ClientSession() as session:
        await client.refresh_if_needed(session)

        for room in await client.get_groups(session):  # the rooms you subscribe to
            print(room["id"], room["name"])


asyncio.run(main())
```

### 3. Keep a backup

`SyncManager` writes one folder per member with `messages.json` and the media files.

```python
import asyncio
from pathlib import Path

import aiohttp

from pysaka import Client, Group, SyncManager, get_auth_dir


async def backup(output_dir: Path) -> None:
    group = Group.NOGIZAKA46
    client = Client(
        group,
        use_token_storage=True,
        auth_dir=get_auth_dir() / group.value,
        timeline_min_interval=1.0,  # seconds between timeline requests; choose your own pace
    )
    manager = SyncManager(client, output_dir)

    async with aiohttp.ClientSession() as session:
        media_queue: list = []
        for room in await client.get_groups(session):
            if room.get("state") == "closed":  # a closed room has no timeline any more
                continue
            for member in await client.get_members(session, room["id"]):
                await manager.sync_member(session, room, member, media_queue)

        found = await manager.process_media_queue(session, media_queue)
        for member_dir, metadata in found.items():
            await manager.update_message_metadata(member_dir / "messages.json", metadata)


asyncio.run(backup(Path("backup")))
```

Stop when a call raises `RateLimitedError`, and run the backup again later; it continues from what was saved.

### 4. Read blogs (no sign-in)

```python
import asyncio

import aiohttp

from pysaka import Group
from pysaka.blog import get_scraper


async def main() -> None:
    async with aiohttp.ClientSession() as session:
        scraper = get_scraper(Group.HINATAZAKA46, session)
        members = await scraper.get_members()  # {member_id: name}
        member_id = next(iter(members))

        async for post in scraper.get_blogs(member_id):
            print(post.published_at, post.title)


asyncio.run(main())
```

More examples are in [`examples/`](examples).

## Configuration

pysaka uses `structlog` for observability and reads a small set of environment
variables:

| Variable | Effect |
|----------|--------|
| `HAKO_ENV` | `development` (default): pretty-printed, colored console logs. `production`: structured JSON logs with automatic secret redaction. |
| `PYSAKA_ALLOW_PLAINTEXT_KEYRING` | Truthy (`1`/`true`/`yes`/`on`) opts in to the insecure `keyrings.alt` plaintext fallback when no secure OS keyring backend is available (headless/CI/container). Off by default — without it, `TokenManager` raises `NoSecureKeyringError` on such hosts. Requires the `[headless]` extra. |
| `PYSAKA_BROWSER_CHANNEL` | System browser channel (e.g. `chrome`, `msedge`) used by `BrowserAuth.refresh_token_headless`. When set, the silent token refresh drives the installed browser and never downloads Chromium at runtime (avoids a console window in packaged GUI apps). |

## API Reference

[docs/API.md](docs/API.md) describes every class, method and error in detail. The main parts are:

| Part | What it is for |
|------|----------------|
| `BrowserAuth` | Interactive sign-in (`login`) and silent refresh (`refresh_token_headless`) |
| `TokenManager`, `get_token_manager()` | Sign-ins in the system keyring (`pysaka.credentials`) |
| `Client` | Requests to a message service: rooms, members, messages, letters, favorites, profile, news, files |
| `SyncManager` | A local backup: messages, media, letters, profile images, checks for missing media |
| `NogizakaBlogScraper`, `SakurazakaBlogScraper`, `HinatazakaBlogScraper`, `get_scraper()` | Official blogs (`pysaka.blog`) |
| `configure_logging()` | Optional `structlog` setup for your program |

### Exceptions

- `SakaError`: Base exception of pysaka's errors, except `BlogDetailError` and `BlogGoneError` (see below).
- `AuthError`: Authentication related errors.
- `ApiError`: API request errors (includes `status_code` attribute): every failed or refused request except a 404. Also raised when a token refresh met a network error, a timeout, a 5xx or a 200 whose body is not JSON: retry later, the sign-in is usually not lost.
- `RateLimitedError`: HTTP 429 from the API; a subclass of `ApiError` with `retry_after` (seconds, or `None`).
- `SessionExpiredError`: Session invalidated server-side (e.g., logged in from another device).
- `RefreshFailedError`: The token refresh was refused or failed on every available path; log in again.
- `NoSecureKeyringError`: This computer has no secure keyring and the plaintext fallback is not allowed (`pysaka.credentials`).
- `StorageFullError`: The drive that holds the output is full or the user's quota is used up; free space and sync again.
- `BlogListError`: A blog or member list could not be read to its end (`reason`: refused, unreadable or network); a subclass of `ApiError`.
- `BlogDetailError`: The page of one post could not be read; a subclass of `ValueError`.
- `CredentialStoreError`: A strict credential call could not read or change the store.
- `BlogGoneError`: Blog post has been permanently removed (HTTP 404/410); a plain `Exception`, not a `SakaError`.

## Contributing

Contributions are welcome! Please read [CONTRIBUTING.md](CONTRIBUTING.md) for details.

```bash
git clone https://github.com/xebjhm/pysaka.git
cd pysaka
uv sync
uv run pytest
```

## License

MIT, see [LICENSE](LICENSE).
