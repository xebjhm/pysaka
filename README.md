# pysaka

[![PyPI version](https://badge.fury.io/py/pysaka.svg)](https://badge.fury.io/py/pysaka)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](https://opensource.org/licenses/MIT)

[![Build Status](https://github.com/xebjhm/pysaka/actions/workflows/test.yml/badge.svg)](https://github.com/xebjhm/pysaka/actions)

## Disclaimer & Warnings

> [!CAUTION]
> **Use at your own risk.** accessing the API via unauthorized means may violate the Terms of Service of the respective platforms. This library is for educational purposes only.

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


**Async Python client for Sakamichi Groups (Nogizaka46, Sakurazaka46, Hinatazaka46, Yodel) Message API.**

pysaka provides a robust, type-hinted, and async interface to interact with the official Message apps for all supported groups. It handles authentication (via browser), token management, and data retrieval.

## Features
- 🔐 **Browser Authentication**: Seamless interactive login via Playwright (compatible with MFA/SSO).
- 🍪 **Auto-Refresh**: Automatically refreshes access tokens using captured cookies.
- 🚀 **Async/Await**: Built on `aiohttp` for high-performance concurrent requests.
- 📦 **Multi-Group**: Supports Nogizaka46, Sakurazaka46, Hinatazaka46, and Yodel out of the box.
- 📝 **Blog Scraper**: Backup official blogs (HTML + images) for all three groups.
- 🛠️ **Type Hinted**: Ships a PEP 561 `py.typed` marker so downstream `mypy`/`pyright` see the annotations. (A few internal modules — `blog.*`, `client`, `auth`, `logging` — still carry mypy overrides; see `pyproject.toml`.)

## Configuration

pysaka uses `structlog` for observability and reads a small set of environment
variables:

| Variable | Effect |
|----------|--------|
| `HAKO_ENV` | `development` (default): pretty-printed, colored console logs. `production`: structured JSON logs with automatic secret redaction. |
| `PYSAKA_ALLOW_PLAINTEXT_KEYRING` | Truthy (`1`/`true`/`yes`/`on`) opts in to the insecure `keyrings.alt` plaintext fallback when no secure OS keyring backend is available (headless/CI/container). Off by default — without it, `TokenManager` raises `NoSecureKeyringError` on such hosts. Requires the `[headless]` extra. |
| `PYSAKA_BROWSER_CHANNEL` | System browser channel (e.g. `chrome`, `msedge`) used by `BrowserAuth.refresh_token_headless`. When set, the silent token refresh drives the installed browser and never downloads Chromium at runtime (avoids a console window in packaged GUI apps). |

## Installation

Recommended install via `uv`:
```bash
uv add pysaka
```

On a headless/server/CI host with no secure keyring, add the optional extra to
enable the opt-in plaintext credential fallback:
```bash
uv add "pysaka[headless]"
# then set PYSAKA_ALLOW_PLAINTEXT_KEYRING=1 to actually allow it
```

For development:
```bash
git clone https://github.com/xebjhm/pysaka.git
cd pysaka
uv sync
```

## Quick Start

### 1. Authentication
Use `BrowserAuth` to log in interactively. This launches a browser window for you to enter credentials.

```python
import asyncio
from pysaka import BrowserAuth, Group

async def login():
    creds = await BrowserAuth.login(Group.NOGIZAKA46)
    print(creds['access_token'])

asyncio.run(login())
```

### 2. Fetching Data
Initialize the `Client` with your credentials.

```python
import asyncio
import aiohttp
from pysaka import Client, Group

async def main():
    # ... assume creds obtained via BrowserAuth ...
    token = "YOUR_ACCESS_TOKEN"

    async with aiohttp.ClientSession() as session:
        client = Client(Group.NOGIZAKA46, access_token=token)

        # Get Profile
        profile = await client.get_profile(session)
        print(f"Hello, {profile['nickname']}!")

        # Get Groups (Members)
        groups = await client.get_groups(session)
        for g in groups:
            print(f"{g['name']} (ID: {g['id']})")

asyncio.run(main())
```

### 3. Blog Scraping (No Auth Required)
Scrape official blogs for any group without authentication.

```python
import asyncio
import aiohttp
from pysaka.blog import NogizakaBlogScraper, HinatazakaBlogScraper, SakurazakaBlogScraper

async def scrape_blogs():
    async with aiohttp.ClientSession() as session:
        scraper = NogizakaBlogScraper(session)

        # Get all active members
        members = await scraper.get_members()
        print(f"Found {len(members)} members")

        # Get blogs for a specific member
        async for blog in scraper.get_blogs(member_id="some_member_code"):
            print(f"{blog.title} - {blog.published_at}")

asyncio.run(scrape_blogs())
```

## API Reference

### `Client`
The main entry point.

- `__init__(group, access_token, ...)`: Initialize client.
- `get_profile(session)`: Get current user profile.
- `get_groups(session)`: List subscribed members/groups.
- `get_messages(session, group_id, ...)`: Fetch messages timeline.
- `get_news(session)`: Fetch official announcements.
- `get_tags(session)`: Fetch tags.
- `get_fc_contents(session)`: Fetch Fan Club content.
- `get_organizations(session)`: Fetch organizations.
- `get_products(session, product_type)`: Fetch products (subscriptions).
- `post_json(session, endpoint, data)`: Perform JSON POST requests.
- `delete_json(session, endpoint)`: Perform DELETE requests.
- `download_file(session, url, filepath)`: Download a file to local filesystem.
- `get_member(session, member_id)`: Fetch one member's public profile (works for members no longer in a room's list).
- `get_account(session)`: Fetch user account information.
- `get_letters(session, group_id)`: Fetch user's sent letters/cards.
- `get_past_messages(session, group_id, *, strict=False)`: Fetch historical messages. With `strict=True` it returns `None` when the server answered 404 or the response has no `messages` list, instead of `[]`. A refused request, a server error or a network error raises `ApiError` either way.
- `get_subscription_streak(session, group_id)`: Fetch consecutive subscription days.
- `add_favorite(session, message_id)`: Add a message to favorites.
- `remove_favorite(session, message_id)`: Remove a message from favorites.
- `refresh_if_needed(session)`: Lazy token refresh if expiring soon.

### Credential Management

- `get_token_manager()`: Get the singleton `TokenManager` instance for secure credential storage.
- `TokenManager.save_session(group, access_token, ...)`: Save session credentials to system keyring.
- `TokenManager.load_session(group)`: Load stored session credentials.
- `TokenManager.delete_session(group)`: Remove stored credentials.
- `TokenManager.load_session_strict(group)` / `delete_session_strict(group)`: The same, but a store that cannot be read or refuses the delete raises `CredentialStoreError` instead of looking like "no session".

### `BrowserAuth`
Helper for OAuth2 flow.

- `login(group, headless=False, ...)`: Perform login and capture tokens.

### Blog Scrapers
Public blog scrapers (no authentication required).

- `NogizakaBlogScraper(session)`: Nogizaka46 official blog.
- `SakurazakaBlogScraper(session)`: Sakurazaka46 official blog.
- `HinatazakaBlogScraper(session)`: Hinatazaka46 official blog.

Each scraper provides:
- `get_members()`: Get dict of member_id -> member_name.
- `get_blogs(member_id, since_date=None, *, skipped=None)`: AsyncIterator of BlogEntry objects; posts left out are appended to the list `skipped`.
- `get_blog_detail(blog_id, member_id=None)`: Fetch single blog by ID.

### Exceptions

- `SakaError`: Base exception of pysaka's errors, except `BlogDetailError` and `BlogGoneError` (see below).
- `AuthError`: Authentication related errors.
- `ApiError`: API request errors (includes `status_code` attribute): every failed or refused request except a 404. Also raised when a token refresh met a network error, a timeout, a 5xx or a 200 whose body is not JSON: retry later, the sign-in is usually not lost.
- `RateLimitedError`: HTTP 429 from the API; a subclass of `ApiError` with `retry_after` (seconds, or `None`).
- `SessionExpiredError`: Session invalidated server-side (e.g., logged in from another device).
- `RefreshFailedError`: The token refresh was refused or failed on every available path; log in again.
- `BlogListError`: A blog or member list could not be read to its end (`reason`: refused, unreadable or network); a subclass of `ApiError`.
- `BlogDetailError`: The page of one post could not be read; a subclass of `ValueError`.
- `CredentialStoreError`: A strict credential call could not read or change the store.
- `BlogGoneError`: Blog post has been permanently removed (HTTP 404/410); a plain `Exception`, not a `SakaError`.

## Contributing
Contributions are welcome! Please read [CONTRIBUTING.md](CONTRIBUTING.md) for details.

## License
MIT
