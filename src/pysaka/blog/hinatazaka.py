"""Hinatazaka46 blog scraper implementation."""

from __future__ import annotations

import asyncio
import re
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Literal

import aiohttp
import structlog
from bs4 import BeautifulSoup

from .base import (
    BaseBlogScraper,
    BlogDetailError,
    BlogEntry,
    BlogGoneError,
    MemberInfo,
    SkippedPost,
    parse_jp_birthday,
)
from .config import (
    DETAIL_DELAY,
    FULL_CONTENT_PAGE_DELAY,
    MAX_PAGES_SAFETY_CAP,
    PAGE_DELAY,
    is_before_since_date,
    parse_jst_datetime,
)

logger = structlog.get_logger(__name__)

LABEL_TAGS = "td"
VALUE_TAGS = "td"


def parse_birthday_from_profile(html: str) -> str | None:
    """Extract the birthday from an artist profile page.

    Finds the cell labelled ``生年月日`` and parses the following sibling.

    Args:
        html: Artist profile page HTML.

    Returns:
        ``"YYYY-MM-DD"`` or ``None`` when absent or unparsable.
    """
    soup = BeautifulSoup(html, "html.parser")
    for label in soup.find_all(LABEL_TAGS):
        if label.get_text(strip=True) == "生年月日":
            value = label.find_next_sibling(VALUE_TAGS)
            if value is not None:
                return parse_jp_birthday(value.get_text(strip=True))
    return None


class HinatazakaBlogScraper(BaseBlogScraper):
    """Scraper for Hinatazaka46 official blog.

    Uses HTML scraping from www.hinatazaka46.com.

    The member blog list page uses a ct parameter that pre-filters
    .p-blog-article elements to show only the target member's blogs.
    Pagination continues until no articles are found.

    Attributes:
        base_url: Base URL for Hinatazaka46 official site.
    """

    base_url = "https://www.hinatazaka46.com"

    # Group/official account names to exclude from member lists.
    _GROUP_ACCOUNT_NAMES = frozenset({"日向坂46"})

    async def get_members(self) -> dict[str, str]:
        """Fetch available blog members from the public website.

        Scrapes the member list page to get member IDs and names.
        No authentication required.

        Returns:
            Dictionary mapping member_id (ct parameter) to member_name. Empty when the
            page answered 200 but no member could be read from it (logged as
            ``member_list_without_members``), e.g. a maintenance page: it does not
            mean that the group has no members.

        Raises:
            BlogListError: If the page was refused (a status other than 200) or could not
                be decoded, or on a network error or a timeout.
        """
        url = f"{self.base_url}/s/official/diary/member"
        params = {"ima": "0000"}

        html = await self._get_list_text(url, params, "failed_to_fetch_members")
        soup = BeautifulSoup(html, "html.parser")

        members: dict[str, str] = {}
        # Look for member links in the member list
        links = soup.select('a[href*="ct="]')
        for link in links:
            href = str(link.get("href", ""))
            match = re.search(r"ct=(\d+)", href)
            if match:
                member_id = match.group(1)
                # Get member name from the link text or parent element
                name = link.get_text(strip=True)
                if not name:
                    # Try parent element
                    parent = link.find_parent("div")
                    if parent:
                        name_elem = parent.select_one(".name, .p-blog-member__name")
                        if name_elem:
                            name = name_elem.get_text(strip=True)
                if name and member_id not in members and name not in self._GROUP_ACCOUNT_NAMES:
                    members[member_id] = name

        if not members:
            logger.warning("member_list_without_members", site="hinatazaka46", links=len(links), kept=0)
        return members

    async def get_members_with_thumbnails(self) -> list[MemberInfo]:
        """Fetch blog members with their profile thumbnail URLs.

        Unlike :meth:`get_members`, a refused page gives no members, not an error.

        Scrapes the artist search page to get member profile images.
        Also scrapes the diary member page to catch mascots like ポカ.
        No authentication required.

        Returns:
            List of MemberInfo objects with id, name, and thumbnail_url.
            Names are the raw link text (kanji name immediately followed by
            the kana reading); cached by consumers, so left unchanged.
        """
        return await self._scrape_members(artist_page_only=False)

    async def _scrape_members(self, *, artist_page_only: bool) -> list[MemberInfo]:
        """Scrape members; ``artist_page_only`` yields clean names and no mascots.

        With ``artist_page_only`` the name is read from the ``.c-member__name``
        element only (excluding ``.c-member__kana``) and the diary page, which
        lists non-member accounts such as ポカ, is not scraped.
        """
        members: list[MemberInfo] = []
        seen_ids: set[str] = set()

        # First, scrape the artist search page
        artist_url = f"{self.base_url}/s/official/search/artist"
        params = {"ima": "0000"}

        async with self.session.get(artist_url, params=params) as resp:
            if resp.status == 200:
                html = await resp.text()
                soup = BeautifulSoup(html, "html.parser")

                # Find all member links with artist IDs
                for link in soup.select('a[href*="/artist/"]'):
                    href = str(link.get("href", ""))
                    match = re.search(r"/artist/(\d+)", href)
                    if not match:
                        continue

                    member_id = match.group(1)
                    if member_id in seen_ids:
                        continue
                    seen_ids.add(member_id)

                    # Find the image within or near the link
                    img = link.select_one("img")
                    if not img:
                        # Try parent container
                        parent = link.find_parent("li") or link.find_parent("div")
                        if parent:
                            img = parent.select_one("img")

                    thumbnail_url = ""
                    if img:
                        src = img.get("src", "")
                        if src:
                            thumbnail_url = self.normalize_url(src)

                    # Get member name from link text or nearby elements
                    name = link.get_text(strip=True)
                    if artist_page_only:
                        name_elem = link.select_one(".c-member__name")
                        name = name_elem.get_text(strip=True) if name_elem else name
                    if not name or name.isspace():
                        # Try to find name in parent or sibling elements
                        parent = link.find_parent("li") or link.find_parent("div")
                        if parent:
                            # Look for text content
                            for child in parent.stripped_strings:
                                if child and not child.isspace():
                                    name = child
                                    break

                    if name and thumbnail_url and name not in self._GROUP_ACCOUNT_NAMES:
                        members.append(
                            MemberInfo(
                                id=member_id,
                                name=name,
                                thumbnail_url=thumbnail_url,
                            )
                        )
            else:
                logger.warning(
                    "failed_to_fetch_artist_list",
                    status=resp.status,
                    url=artist_url,
                )

        if artist_page_only:
            return members

        # Also scrape the diary member page to catch mascots like ポカ
        diary_url = f"{self.base_url}/s/official/diary/member"
        async with self.session.get(diary_url, params=params) as resp:
            if resp.status == 200:
                html = await resp.text()
                soup = BeautifulSoup(html, "html.parser")

                # Find member items with ct parameter (blog member list)
                for link in soup.select('a[href*="ct="]'):
                    href = str(link.get("href", ""))
                    match = re.search(r"ct=(\d+)", href)
                    if not match:
                        continue

                    member_id = match.group(1)
                    if member_id in seen_ids:
                        continue
                    seen_ids.add(member_id)

                    # Find the container for this member
                    container = link.find_parent("li") or link.find_parent("div")
                    if not container:
                        continue

                    # Find the image
                    img = container.select_one("img")
                    thumbnail_url = ""
                    if img:
                        src = img.get("src", "")
                        if src:
                            thumbnail_url = self.normalize_url(src)

                    # Get member name
                    name_elem = container.select_one(".name, .p-blog-member__name")
                    name = name_elem.get_text(strip=True) if name_elem else ""
                    if not name:
                        name = link.get_text(strip=True)

                    if name and thumbnail_url and name not in self._GROUP_ACCOUNT_NAMES:
                        members.append(
                            MemberInfo(
                                id=member_id,
                                name=name,
                                thumbnail_url=thumbnail_url,
                            )
                        )
            else:
                logger.warning(
                    "failed_to_fetch_diary_member_list",
                    status=resp.status,
                    url=diary_url,
                )

        logger.info(
            "fetched_members_with_thumbnails",
            count=len(members),
        )
        return members

    async def get_member_birthdays(self) -> dict[str, str]:
        """Fetch member birthdays from the artist profile pages.

        Returns:
            Mapping of member display name to ``"YYYY-MM-DD"``; members whose
            profile has no parsable birthday are omitted.
        """
        try:
            # Artist page only: clean names, and no diary-only accounts (ポカ)
            # that have no /artist/{id} profile.
            members = await self._scrape_members(artist_page_only=True)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            logger.warning("birthdays_unavailable", error_type=type(e).__name__)
            return {}
        if not members:
            logger.warning("birthdays_unavailable", status=None)
            return {}
        return await self._collect_profile_birthdays(
            members,
            lambda member_id: f"{self.base_url}/s/official/artist/{member_id}",
            parse_birthday_from_profile,
        )

    async def get_blogs_metadata(
        self,
        member_id: str,
        since_date: datetime | None = None,
        max_pages: int = 3,
        member_name: str | None = None,
    ) -> AsyncIterator[BlogEntry]:
        """Yield blog metadata (lightweight) for a specific member.

        FAST: Parses list pages only, NO detail fetches required.
        Use this for sync_blog_metadata() to quickly index blogs.

        The ct parameter filters .p-blog-article elements to show only
        the target member's blogs. Pagination continues until no articles found.

        A page that answers 200 without any post entry ends the listing (logged as
        ``blog_list_page_without_entries``). So a page served with 200 that is not a
        list page (a maintenance page) cannot be told from the end of the list.

        Args:
            member_id: The member's UUID (ct parameter).
            since_date: If provided, stop when reaching blogs before this date.
            max_pages: Maximum pages to fetch (default 3).
                       Use a high value to fetch complete blog history.
            member_name: Not used for Hinatazaka (list is already filtered by ct).
                       Included for interface compatibility.

        Yields:
            BlogEntry objects with id, title, published_at, url, images.
            content will be empty - fetch with get_blog_detail() when needed.

        Raises:
            BlogListError: If a list page could not be read (after yielding the
                entries of the pages before it).
                Other exceptions pass through, see :class:`BaseBlogScraper`.
        """
        page = 0
        seen_ids: set[str] = set()
        # PY-MGR-05: the safety cap only clamps the loop when the caller's
        # max_pages exceeds it (an "unbounded" full-history request); a bounded
        # caller max_pages is honored exactly and is not a cap event.
        effective_max = min(max_pages, MAX_PAGES_SAFETY_CAP)
        capped = max_pages > MAX_PAGES_SAFETY_CAP

        while page < effective_max:
            url = f"{self.base_url}/s/official/diary/member/list"
            params = {"ima": "0000", "ct": member_id, "page": page}

            html = await self._get_list_text(url, params, "blog_list_fetch_failed", member_id=member_id, page=page)
            soup = BeautifulSoup(html, "html.parser")

            # .p-blog-article elements are pre-filtered by ct parameter
            # All articles on this page belong to the target member
            articles = soup.select(".p-blog-article")

            if not articles:
                logger.info(
                    "blog_list_page_without_entries",
                    member_id=member_id,
                    page=page,
                    yielded=len(seen_ids),
                    method="get_blogs_metadata",
                )
                break

            for article in articles:
                link = article.select_one('a[href*="/diary/detail/"]')
                if not link:
                    continue

                href = link.get("href", "")
                match = re.search(r"/diary/detail/(\d+)", href)
                if not match:
                    continue

                blog_id = match.group(1)
                if blog_id in seen_ids:
                    continue
                seen_ids.add(blog_id)

                # Get member name from article (for metadata)
                name_elem = article.select_one(".c-blog-article__name")
                member_name = name_elem.get_text(strip=True) if name_elem else ""

                # Parse title
                title_elem = article.select_one(".c-blog-article__title")
                title = title_elem.get_text(strip=True) if title_elem else ""

                # Extract date (format: "2024.1.23 16:03")
                date_elem = article.select_one(".c-blog-article__date")
                date_text = date_elem.get_text(strip=True) if date_elem else ""
                published_at = parse_jst_datetime(date_text)

                # Check date filter. PY-MGR-03: compare at day granularity so
                # the "%Y.%m.%d" date-only fallback (midnight JST) does not skip
                # a same-day newer blog against a time-precision cursor.
                if is_before_since_date(published_at, since_date):
                    return

                # Extract first image if present
                images: list[str] = []
                img = article.select_one("img")
                if img:
                    src = img.get("src", "")
                    if src:
                        images.append(self.normalize_url(src))

                blog_url = self.normalize_url(href)

                yield BlogEntry(
                    id=blog_id,
                    title=title,
                    content="",  # Empty - fetch with get_blog_detail() when needed
                    published_at=published_at,
                    url=blog_url,
                    images=images,
                    member_id=member_id,
                    member_name=member_name,
                )

            page += 1
            await asyncio.sleep(PAGE_DELAY)

        # PY-MGR-05: warn when the safety cap (not an empty page) terminated a
        # full-history request so truncation of a prolific member is not silent.
        if capped and page >= effective_max:
            logger.warning(
                "blog_pagination_safety_cap_hit",
                member_id=member_id,
                pages_fetched=page,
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

        NOTE: This is SLOW - fetches full detail for each blog found.
        For metadata sync, use get_blogs_metadata() instead.

        The ct parameter filters .p-blog-article elements to show only
        the target member's blogs. Pagination continues until no articles found.

        A page that answers 200 without any post entry ends the listing (logged as
        ``blog_list_page_without_entries``). So a page served with 200 that is not a
        list page (a maintenance page) cannot be told from the end of the list.

        Args:
            member_id: The member's UUID (ct parameter).
            since_date: If provided, stop when reaching blogs before this date.
            skipped: Caller-owned list that gets one ``SkippedPost`` per listed post
                that is left out.

        Yields:
            BlogEntry objects with full content for each blog post found.

        Raises:
            BlogListError: If a list page could not be read, or any page met a network
                error or a timeout (after yielding the entries before it).
                Other exceptions pass through, see :class:`BaseBlogScraper`.
        """
        page = 0
        seen_ids: set[str] = set()
        yielded = 0

        while page < MAX_PAGES_SAFETY_CAP:
            url = f"{self.base_url}/s/official/diary/member/list"
            params = {"ima": "0000", "ct": member_id, "page": page}

            html = await self._get_list_text(url, params, "blog_list_fetch_failed", member_id=member_id, page=page)
            soup = BeautifulSoup(html, "html.parser")

            # .p-blog-article elements are pre-filtered by ct parameter
            # All articles on this page belong to the target member
            articles = soup.select(".p-blog-article")

            if not articles:
                logger.info(
                    "blog_list_page_without_entries",
                    member_id=member_id,
                    page=page,
                    yielded=yielded,
                    method="get_blogs",
                )
                break

            for article in articles:
                link = article.select_one('a[href*="/diary/detail/"]')
                if not link:
                    continue

                href = link.get("href", "")
                match = re.search(r"/diary/detail/(\d+)", href)
                if not match:
                    continue

                blog_id = match.group(1)
                if blog_id in seen_ids:
                    continue
                seen_ids.add(blog_id)

                # Fetch full blog detail
                try:
                    entry = await self.get_blog_detail(blog_id)
                    entry.member_id = member_id

                    # Check date filter with the time-precision detail date.
                    # A None date (unparseable, PY-MGR-04) is not "before" —
                    # yield it rather than truncating history.
                    if since_date is not None and entry.published_at is not None and entry.published_at < since_date:
                        return

                    yielded += 1
                    yield entry

                    # Polite delay between requests
                    await asyncio.sleep(DETAIL_DELAY)
                except BlogGoneError as e:
                    # Blog was deleted between list and detail fetch.
                    # Skip it and continue yielding remaining older blogs.
                    logger.info(
                        "blog_detail_gone",
                        blog_id=blog_id,
                        error=str(e),
                    )
                    if skipped is not None:
                        skipped.append(SkippedPost(blog_id, "gone"))
                except ValueError as e:
                    # A plain ValueError comes from parsing the page.
                    reason: Literal["refused", "unreadable"] = (
                        e.reason if isinstance(e, BlogDetailError) else "unreadable"
                    )
                    logger.warning(
                        "blog_detail_fetch_failed",
                        blog_id=blog_id,
                        reason=reason,
                        error_type=type(e).__name__,
                        status=getattr(e, "status_code", None),
                    )
                    if skipped is not None:
                        skipped.append(SkippedPost(blog_id, reason))
                except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                    # Not skipped: without a connection every further post would fail too.
                    raise self._network_failure(
                        e, "blog_detail_fetch_failed", member_id=member_id, blog_id=blog_id
                    ) from e

            page += 1
            await asyncio.sleep(FULL_CONTENT_PAGE_DELAY)

        # PY-MGR-05: warn when the safety cap terminated a full-history fetch.
        if page >= MAX_PAGES_SAFETY_CAP:
            logger.warning(
                "blog_pagination_safety_cap_hit",
                member_id=member_id,
                pages_fetched=page,
                cap=MAX_PAGES_SAFETY_CAP,
                method="get_blogs",
            )

    async def get_blog_detail(self, blog_id: str, member_id: str | None = None) -> BlogEntry:
        """Fetch the full content of a specific blog post.

        Args:
            blog_id: The unique identifier of the blog post.
            member_id: Optional member ID (unused for Hinatazaka - direct URL access).

        Returns:
            A BlogEntry with full content.

        Raises:
            BlogGoneError: If the post was permanently removed (HTTP 404/410).
            BlogDetailError: If the page answered with another status than 200 or has no
                content element (a subclass of ``ValueError``).
        """
        # member_id is unused - Hinatazaka has direct detail URLs
        _ = member_id
        url = f"{self.base_url}/s/official/diary/detail/{blog_id}"
        params = {"ima": "0000", "cd": "member"}

        async with self.session.get(url, params=params) as resp:
            if resp.status in (404, 410):
                raise BlogGoneError(f"Blog {blog_id} has been removed (HTTP {resp.status})")
            if resp.status != 200:
                raise BlogDetailError(
                    f"Failed to fetch blog {blog_id}: HTTP {resp.status}", resp.status, reason="refused"
                )

            try:
                html = await resp.text()
            except UnicodeDecodeError as e:
                raise BlogDetailError(f"Blog {blog_id} could not be decoded", 200, reason="unreadable") from e
            return self._parse_blog_detail(html, blog_id, str(resp.url))

    def _parse_blog_detail(self, html: str, blog_id: str, url: str) -> BlogEntry:
        """Parse a blog detail page HTML into a BlogEntry.

        Args:
            html: Raw HTML content.
            blog_id: The blog ID.
            url: The full URL of the blog.

        Returns:
            Parsed BlogEntry.

        Raises:
            BlogDetailError: If the content element is not found (one that is there
                but empty is a valid post).
        """
        soup = BeautifulSoup(html, "html.parser")

        # Extract title
        title_elem = soup.select_one(".c-blog-article__title")
        title = title_elem.get_text(strip=True) if title_elem else ""

        # Extract date
        date_elem = soup.select_one(".c-blog-article__date time")
        date_text = date_elem.get_text(strip=True) if date_elem else ""
        published_at = parse_jst_datetime(date_text)

        # Extract member name
        name_elem = soup.select_one(".c-blog-article__name a")
        member_name = name_elem.get_text(strip=True) if name_elem else ""

        # Extract member ID from name link
        member_id = ""
        if name_elem:
            href = name_elem.get("href", "")
            ct_match = re.search(r"ct=(\d+)", href)
            if ct_match:
                member_id = ct_match.group(1)

        # Extract content
        content_elem = soup.select_one(".c-blog-article__text")
        if content_elem is None:
            # E.g. a maintenance page: not an empty post, but one that was not read.
            logger.warning("blog_detail_content_missing", blog_id=blog_id)
            raise BlogDetailError(f"Blog {blog_id}: no content element in the page", 200, reason="unreadable")

        # Get raw HTML content and normalize URLs within it
        content = self.normalize_html_urls(str(content_elem))

        # Extract image URLs
        images: list[str] = []
        for img in content_elem.select("img"):
            src = img.get("src", "")
            if src:
                images.append(self.normalize_url(src))

        return BlogEntry(
            id=blog_id,
            title=title,
            content=content,
            published_at=published_at,
            url=url,
            images=images,
            member_id=member_id,
            member_name=member_name,
        )
