"""Nogizaka46 blog scraper implementation."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any

import aiohttp
import structlog
from bs4 import BeautifulSoup

from .base import (
    BaseBlogScraper,
    BlogDetailError,
    BlogEntry,
    BlogGoneError,
    BlogListError,
    MemberInfo,
    SkippedPost,
    parse_jp_birthday,
)
from .config import (
    FULL_CONTENT_PAGE_DELAY,
    MAX_PAGES_SAFETY_CAP,
    PAGE_DELAY,
    is_before_since_date,
    parse_jst_datetime,
)

logger = structlog.get_logger(__name__)


def parse_jsonp(text: str, callback: str = "res") -> dict[str, Any]:
    """Parse a JSONP response into a dictionary.

    Args:
        text: Raw JSONP response text.
        callback: The callback function name (default: "res").

    Returns:
        Parsed JSON dictionary.

    Raises:
        ValueError: If the JSONP format is invalid.
    """
    prefix = f"{callback}("
    if not text.startswith(prefix):
        raise ValueError(f"Invalid JSONP format: expected '{prefix}' prefix")

    # Find the matching closing parenthesis
    # The format is: res({...}) or res({...});
    # Strip trailing semicolon and whitespace, then remove the closing paren
    text = text.strip().rstrip(";")
    if not text.endswith(")"):
        raise ValueError("Invalid JSONP format: missing closing parenthesis")
    json_str = text[len(prefix) : -1]
    result: dict[str, Any] = json.loads(json_str)
    return result


def _data_rows(payload: Any, **context: Any) -> list[dict[str, Any]]:
    """The ``data`` list of an API answer (every answer has one, empty at the end of a list).

    Rows without a ``code`` stay in the result, for the caller to pass over; their
    count is logged once with ``context``.

    Raises:
        ValueError: If there is no such list, e.g. in an error answer sent with HTTP 200, or
            if a row is not an object or its ``code`` is not a plain value: such a row
            cannot be named, so leaving it out would lose it silently. Also if there are
            rows and none has a ``code``: that is not the end of a list.
    """
    rows = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("no data list in the answer")
    if any(not isinstance(row, dict) or isinstance(row.get("code"), (dict, list)) for row in rows):
        raise ValueError("a row of the data list cannot be read")
    without_code = sum(not row.get("code") for row in rows)
    if without_code:
        logger.warning("blog_api_rows_without_code", count=without_code, rows=len(rows), **context)
        if without_code == len(rows):
            raise ValueError("no row of the data list has a code")
    return rows


def _field_text(row: dict[str, Any], key: str) -> str:
    """A field of a row as text; empty when it is absent or null."""
    value = row.get(key)
    return "" if value is None else str(value)


def birthdays_from_member_json(data: dict[str, Any]) -> dict[str, str]:
    """Map member name to ``YYYY-MM-DD`` from the member list JSON.

    Reads each ``data["data"]`` entry's ``name`` and ``birthday`` (the key may
    be absent). Group accounts (codes 46 / 10001) are skipped.

    Args:
        data: Parsed member list payload.

    Returns:
        Mapping of member name to ISO birthday; unparsable entries omitted.
    """
    result: dict[str, str] = {}
    for member in data.get("data", []):
        if not isinstance(member, dict):
            continue
        if member.get("code") in ("46", "10001"):
            continue
        name = member.get("name")
        birthday = parse_jp_birthday(str(member.get("birthday") or ""))
        if name and birthday:
            result[name] = birthday
    return result


class NogizakaBlogScraper(BaseBlogScraper):
    """Scraper for Nogizaka46 official blog.

    Uses JSON API from www.nogizaka46.com with JSONP callbacks.
    The API returns full blog content, so detail fetching is optional.

    Attributes:
        base_url: Base URL for Nogizaka46 official site.
        message_api_url: Base URL for message API (used for member metadata).
    """

    base_url = "https://www.nogizaka46.com"
    message_api_url = "https://api.message.nogizaka46.com"

    async def get_members(self) -> dict[str, str]:
        """Fetch available blog members from the JSON API.

        Returns:
            Dictionary mapping member_id (code) to member_name, for the active members
            only. Empty when the answer has a ``data`` list but no row of it is a
            named active member (logged as ``member_list_without_members``): it does
            not mean that the group has no members.

        Raises:
            BlogListError: If the request was refused (a status other than 200), the
                answer could not be decoded or parsed or has no usable ``data`` list
                (see :func:`_data_rows`), or on a network error or a timeout.
        """
        url = f"{self.base_url}/s/n46/api/list/member"
        params = {"callback": "res"}

        text = await self._get_list_text(url, params, "failed_to_fetch_members")
        try:
            rows = _data_rows(parse_jsonp(text))
            members = {
                member["code"]: member["name"]
                for member in rows
                if member.get("code")
                and member.get("name")
                and member.get("graduation") == "NO"  # Active members only
                and member.get("code") not in ("46", "10001")  # Exclude group accounts
            }
        except ValueError as e:  # JSONDecodeError included
            logger.warning(
                "failed_to_parse_members",
                error_type=type(e).__name__,
            )
            raise BlogListError("Member list could not be read", 200, reason="unreadable") from e
        if not members:
            logger.warning("member_list_without_members", site="nogizaka46", rows=len(rows), kept=0)
        return members

    async def get_members_with_thumbnails(self) -> list[MemberInfo]:
        """Fetch blog members with their profile thumbnail URLs.

        Unlike :meth:`get_members`, a refused or unreadable list gives no members, not an error.

        Uses the same JSON API as get_members but also extracts
        thumbnail URLs from the member data.

        Returns:
            List of MemberInfo objects with id, name, and thumbnail_url.
        """
        url = f"{self.base_url}/s/n46/api/list/member"
        params = {"callback": "res"}

        async with self.session.get(url, params=params) as resp:
            if resp.status != 200:
                logger.warning(
                    "failed_to_fetch_members_with_thumbnails",
                    status=resp.status,
                    url=url,
                )
                return []

            text = await resp.text()
            try:
                data = parse_jsonp(text)
                members: list[MemberInfo] = []
                for member in data.get("data", []):
                    if not member.get("code") or not member.get("name"):
                        continue
                    if member.get("graduation") != "NO":
                        continue  # Skip graduated members
                    if member.get("code") in ("46", "10001"):
                        continue  # Skip group accounts

                    # Build thumbnail URL from member image field
                    thumbnail_url = ""
                    if member.get("img"):
                        thumbnail_url = self.normalize_url(member["img"])

                    members.append(
                        MemberInfo(
                            id=member["code"],
                            name=member["name"],
                            thumbnail_url=thumbnail_url,
                        )
                    )
                return members
            except (ValueError, json.JSONDecodeError) as e:
                logger.warning(
                    "failed_to_parse_members_with_thumbnails",
                    error=str(e),
                )
                return []

    async def get_member_birthdays(self) -> dict[str, str]:
        """Fetch member birthdays from the member list JSON API.

        Returns:
            Mapping of member name to ``"YYYY-MM-DD"``. Empty when the API does
            not answer 200 (it has been seen answering 202 with no body) or the
            payload cannot be parsed.
        """
        url = f"{self.base_url}/s/n46/api/list/member"
        try:
            async with self.session.get(url, params={"callback": "res"}) as resp:
                if resp.status != 200:
                    logger.warning("birthdays_unavailable", status=resp.status)
                    return {}
                text = await resp.text()
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            logger.warning("birthdays_unavailable", error_type=type(e).__name__)
            return {}
        try:
            birthdays = birthdays_from_member_json(parse_jsonp(text))
        except (ValueError, json.JSONDecodeError) as e:
            logger.warning("birthdays_unavailable", status=200, error_type=type(e).__name__)
            return {}
        logger.info("birthdays_fetched", count=len(birthdays))
        return birthdays

    async def _read_list_page(
        self, url: str, params: dict[str, Any], member_id: str, offset: int
    ) -> list[dict[str, Any]]:
        """Fetch the rows of one blog list page; an empty list is the end of the list.

        Raises:
            BlogListError: On any failure, see its ``reason``.
        """
        text = await self._get_list_text(url, params, "blog_list_fetch_failed", member_id=member_id, offset=offset)
        try:
            return _data_rows(parse_jsonp(text), member_id=member_id, offset=offset)
        except ValueError as e:  # JSONDecodeError included
            logger.warning(
                "failed_to_parse_blog_list",
                error_type=type(e).__name__,
                member_id=member_id,
                offset=offset,
            )
            raise BlogListError(f"Blog list at offset {offset} could not be read", 200, reason="unreadable") from e

    async def get_blogs_metadata(
        self,
        member_id: str,
        since_date: datetime | None = None,
        max_pages: int = 3,
        member_name: str | None = None,
    ) -> AsyncIterator[BlogEntry]:
        """Yield blog metadata (lightweight) for a specific member.

        FAST: Uses JSON API, only extracts basic metadata.
        Skips heavy HTML parsing of content for images.

        Args:
            member_id: The member's code (ct parameter).
            since_date: If provided, stop when reaching blogs before this date.
            max_pages: Maximum pages to fetch per member.

        Yields:
            BlogEntry objects with metadata only.

        Raises:
            BlogListError: If a list page could not be read (after yielding the
                entries of the pages before it).
                Other exceptions pass through, see :class:`BaseBlogScraper`.
        """
        offset = 0
        page_size = 32
        seen_ids: set[str] = set()
        page_count = 0
        # PY-MGR-05: apply the safety cap uniformly. It only clamps the loop when
        # the caller's max_pages exceeds it (an "unbounded" full-history request);
        # a bounded caller max_pages is honored exactly and is not a cap event.
        effective_max = min(max_pages, MAX_PAGES_SAFETY_CAP)
        capped = max_pages > MAX_PAGES_SAFETY_CAP

        while page_count < effective_max:
            url = f"{self.base_url}/s/n46/api/list/blog"
            params = {
                "ct": member_id,
                "rw": page_size,
                "st": offset,
                "callback": "res",
            }

            blogs = await self._read_list_page(url, params, member_id, offset)
            if not blogs:
                break

            found_new = False
            for blog in blogs:
                blog_id = blog.get("code", "")
                if not blog_id or blog_id in seen_ids:
                    continue

                seen_ids.add(blog_id)
                found_new = True

                # Parse date
                published_at = parse_jst_datetime(_field_text(blog, "date"))

                # PY-MGR-03: compare at day granularity (Nogizaka dates are
                # time-precision, so this is equivalent for cross-day stops
                # but avoids skipping a same-day newer blog); None date
                # (PY-MGR-04) is never treated as "before".
                if is_before_since_date(published_at, since_date):
                    return

                # Use main image as thumbnail - skip content image parsing
                images: list[str] = []
                main_img = blog.get("img")
                if isinstance(main_img, str) and main_img:
                    images.append(self.normalize_url(main_img))

                yield BlogEntry(
                    id=blog_id,
                    title=_field_text(blog, "title"),
                    content="",  # Empty for metadata-only
                    published_at=published_at,
                    url=_field_text(blog, "link"),
                    images=images,
                    member_id=_field_text(blog, "arti_code"),
                    member_name=_field_text(blog, "name"),
                )

            if not found_new or len(blogs) < page_size:
                break

            offset += page_size
            page_count += 1
            await asyncio.sleep(PAGE_DELAY)

        # PY-MGR-05: warn when the safety cap (not an empty/short page) terminated
        # a full-history request so silent truncation is visible.
        if capped and page_count >= effective_max:
            logger.warning(
                "blog_pagination_safety_cap_hit",
                member_id=member_id,
                pages_fetched=page_count,
                cap=MAX_PAGES_SAFETY_CAP,
                method="get_blogs_metadata",
            )

    async def get_blogs(
        self,
        member_id: str,
        since_date: datetime | None = None,
        *,
        skipped: list[SkippedPost] | None = None,
    ) -> AsyncIterator[BlogEntry]:
        """Yield blog entries with FULL content for a specific member.

        Uses the JSON API which returns full blog content.
        Pagination is handled automatically.

        Args:
            member_id: The member's code (ct parameter).
            since_date: If provided, stop when reaching blogs before this date.
            skipped: Caller-owned list that gets one ``SkippedPost`` per listed post
                that is left out.

        Yields:
            BlogEntry objects for each blog post found.

        Raises:
            BlogListError: If a list page could not be read (after yielding the
                entries of the pages before it).
                Other exceptions pass through, see :class:`BaseBlogScraper`.
        """
        offset = 0
        page_size = 32
        seen_ids: set[str] = set()
        page_count = 0

        while page_count < MAX_PAGES_SAFETY_CAP:
            url = f"{self.base_url}/s/n46/api/list/blog"
            params = {
                "ct": member_id,
                "rw": page_size,
                "st": offset,
                "callback": "res",
            }

            blogs = await self._read_list_page(url, params, member_id, offset)
            if not blogs:
                break

            found_new = False
            for blog in blogs:
                blog_id = blog.get("code", "")
                if not blog_id or blog_id in seen_ids:
                    continue

                seen_ids.add(blog_id)
                found_new = True

                try:
                    entry = self._parse_blog_from_api(blog)

                    # Check date filter with the time-precision API date. A
                    # None date (unparseable, PY-MGR-04) is not treated as
                    # "before" — yield it rather than truncating history.
                    if since_date is not None and entry.published_at is not None and entry.published_at < since_date:
                        return

                    yield entry
                except Exception as e:
                    logger.warning(
                        "blog_parse_failed",
                        blog_id=blog_id,
                        error_type=type(e).__name__,
                    )
                    if skipped is not None:
                        skipped.append(SkippedPost(blog_id, "unreadable"))

            if not found_new or len(blogs) < page_size:
                break

            offset += page_size
            page_count += 1
            await asyncio.sleep(FULL_CONTENT_PAGE_DELAY)

        # PY-MGR-05: warn when the safety cap terminated a full-history fetch.
        if page_count >= MAX_PAGES_SAFETY_CAP:
            logger.warning(
                "blog_pagination_safety_cap_hit",
                member_id=member_id,
                pages_fetched=page_count,
                cap=MAX_PAGES_SAFETY_CAP,
                method="get_blogs",
            )

    async def get_blog_detail(self, blog_id: str, member_id: str | None = None) -> BlogEntry:
        """Fetch the full content of a specific blog post.

        For Nogizaka, the list API already returns full content.
        This method searches through the API to find the specific blog by ID.

        Args:
            blog_id: The unique identifier of the blog post (code).
            member_id: Optional member code (ct parameter) to narrow the search.
                Providing this significantly speeds up lookups for old blogs.

        Returns:
            A BlogEntry with full content.

        Raises:
            BlogGoneError: If the list endpoint answered HTTP 404/410.
            BlogDetailError: If a list page or the post's text could not be read (a
                subclass of ``ValueError``).
            ValueError: If the blog post cannot be found.
        """
        # The Nogizaka API returns full content in list responses.
        # We search through pages to find the blog by ID.
        # If member_id is provided, filter by ct parameter for faster lookup.
        offset = 0
        page_size = 32
        max_pages = MAX_PAGES_SAFETY_CAP

        for _ in range(max_pages):
            url = f"{self.base_url}/s/n46/api/list/blog"
            params: dict[str, str | int] = {
                "rw": page_size,
                "st": offset,
                "callback": "res",
            }
            # Filter by member if provided - significantly speeds up old blog lookups
            if member_id:
                params["ct"] = member_id

            async with self.session.get(url, params=params) as resp:
                if resp.status in (404, 410):
                    raise BlogGoneError(f"Blog {blog_id} has been removed (HTTP {resp.status})")
                if resp.status != 200:
                    raise BlogDetailError(
                        f"Failed to fetch blog list: HTTP {resp.status}", resp.status, reason="refused"
                    )

                try:
                    blogs = _data_rows(parse_jsonp(await resp.text()), blog_id=blog_id, offset=offset)
                except ValueError as e:  # JSONDecodeError and UnicodeDecodeError included
                    raise BlogDetailError("Failed to parse blog API response", 200, reason="unreadable") from e

                if not blogs:
                    break

                # Search for the blog by ID (code field)
                for blog in blogs:
                    if blog.get("code") == blog_id:
                        return self._parse_blog_from_api(blog)

                offset += page_size
                await asyncio.sleep(PAGE_DELAY)

        raise ValueError(f"Blog {blog_id} not found in API")

    def _parse_blog_from_api(self, blog: dict) -> BlogEntry:
        """Parse a blog entry from the JSON API response.

        Args:
            blog: Raw blog data from the API.

        Returns:
            Parsed BlogEntry.

        Raises:
            BlogDetailError: If the post's ``text`` is missing or is not text (an empty
                one is a valid post).
        """
        blog_id = blog.get("code", "")
        title = _field_text(blog, "title")
        content = blog.get("text")
        if not isinstance(content, str):
            raise BlogDetailError(f"Blog {blog_id}: no text in the answer", 200, reason="unreadable")
        url = _field_text(blog, "link")
        member_name = _field_text(blog, "name")
        artist_code = _field_text(blog, "arti_code")

        # Parse date: "2026/01/08 20:17:04"
        published_at = parse_jst_datetime(_field_text(blog, "date"))

        # Extract images from content
        images: list[str] = []
        soup = BeautifulSoup(content, "html.parser")
        for img in soup.select("img"):
            src = img.get("src", "")
            if src:
                images.append(self.normalize_url(src))

        # Also add the main image if present, normalized like the content images
        # so it is absolute and not listed twice.
        main_img = blog.get("img")
        if isinstance(main_img, str) and main_img:
            main_url = self.normalize_url(main_img)
            if main_url not in images:
                images.insert(0, main_url)

        return BlogEntry(
            id=blog_id,
            title=title,
            content=content,
            published_at=published_at,
            url=url,
            images=images,
            member_id=artist_code,
            member_name=member_name,
        )
