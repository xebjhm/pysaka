"""Sakurazaka46 blog scraper implementation."""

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

LABEL_TAGS = ["dt", "td"]
VALUE_TAGS = ["dd", "td"]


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


class SakurazakaBlogScraper(BaseBlogScraper):
    """Scraper for Sakurazaka46 official blog.

    Uses HTML scraping from sakurazaka46.com.

    Attributes:
        base_url: Base URL for Sakurazaka46 official site.
    """

    base_url = "https://sakurazaka46.com"

    # Group/official account names to exclude from member lists.
    # The artist page includes a banner link for the group itself.
    _GROUP_ACCOUNT_NAMES = frozenset({"櫻坂46"})

    async def get_members(self) -> dict[str, str]:
        """Fetch available blog members from the public website.

        Scrapes the artist page to get member IDs and names.
        No authentication required.

        Returns:
            Dictionary mapping member_id (artist ID) to member_name. Empty when the
            page answered 200 but no member could be read from it (logged as
            ``member_list_without_members``), e.g. a maintenance page: it does not
            mean that the group has no members.

        Raises:
            BlogListError: If the page was refused (a status other than 200) or could not
                be decoded, or on a network error or a timeout.
        """
        url = f"{self.base_url}/s/s46/search/artist"
        params = {"ima": "0000"}

        html = await self._get_list_text(url, params, "failed_to_fetch_members")
        soup = BeautifulSoup(html, "html.parser")

        members: dict[str, str] = {}
        # Look for member links in format /s/s46/artist/{ID}
        links = soup.select('a[href*="/s/s46/artist/"]')
        for link in links:
            href = str(link.get("href", ""))
            match = re.search(r"/s/s46/artist/(\d+)", href)
            if match:
                member_id = match.group(1)
                # Get member name - first div contains kanji, second has hiragana
                # We want only the kanji name
                name = ""
                divs = link.select("div")
                if divs:
                    name = divs[0].get_text(strip=True)
                if not name:
                    # Fallback: try img alt attribute
                    img = link.select_one("img")
                    if img:
                        name = str(img.get("alt", ""))
                if name and member_id not in members and name not in self._GROUP_ACCOUNT_NAMES:
                    members[member_id] = name

        if not members:
            logger.warning("member_list_without_members", site="sakurazaka46", links=len(links), kept=0)
        return members

    async def get_members_with_thumbnails(self) -> list[MemberInfo]:
        """Fetch blog members with their profile thumbnail URLs.

        Unlike :meth:`get_members`, a refused page gives no members, not an error.

        Scrapes the artist search page to get member profile images.
        No authentication required.

        Returns:
            List of MemberInfo objects with id, name, and thumbnail_url.
        """
        members: list[MemberInfo] = []
        seen_ids: set[str] = set()

        url = f"{self.base_url}/s/s46/search/artist"
        params = {"ima": "0000"}

        async with self.session.get(url, params=params) as resp:
            if resp.status != 200:
                logger.warning(
                    "failed_to_fetch_members_with_thumbnails",
                    status=resp.status,
                    url=url,
                )
                return []

            html = await resp.text()
            soup = BeautifulSoup(html, "html.parser")

            # Find all member links in format /s/s46/artist/{ID}
            for link in soup.select('a[href*="/s/s46/artist/"]'):
                href = str(link.get("href", ""))
                match = re.search(r"/s/s46/artist/(\d+)", href)
                if not match:
                    continue

                member_id = match.group(1)
                if member_id in seen_ids:
                    continue
                seen_ids.add(member_id)

                # Find the image within the link
                img = link.select_one("img")
                thumbnail_url = ""
                if img:
                    src = img.get("src", "")
                    if src:
                        thumbnail_url = self.normalize_url(src)

                # Get member name - first div contains kanji
                name = ""
                divs = link.select("div")
                if divs:
                    name = divs[0].get_text(strip=True)
                if not name and img:
                    # Fallback: try img alt attribute
                    name = str(img.get("alt", ""))

                if name and thumbnail_url and name not in self._GROUP_ACCOUNT_NAMES:
                    members.append(
                        MemberInfo(
                            id=member_id,
                            name=name,
                            thumbnail_url=thumbnail_url,
                        )
                    )

        return members

    async def get_member_birthdays(self) -> dict[str, str]:
        """Fetch member birthdays from the artist profile pages.

        Returns:
            Mapping of member display name to ``"YYYY-MM-DD"``; members whose
            profile has no parsable birthday are omitted.
        """
        try:
            members = await self.get_members_with_thumbnails()
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            logger.warning("birthdays_unavailable", error_type=type(e).__name__)
            return {}
        if not members:
            logger.warning("birthdays_unavailable", status=None)
            return {}
        return await self._collect_profile_birthdays(
            members,
            lambda member_id: f"{self.base_url}/s/s46/artist/{member_id}",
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

        Two kinds of page that answered 200 end the listing: one without any
        ``li.box`` element (logged as ``blog_list_page_without_entries``), and one
        whose boxes hold no new post (logged as
        ``blog_list_page_without_new_entries``): no box has a post link, or every
        linked post was already listed or, with ``member_name``, is another member's.
        So a page served with 200 that is not a list page (a maintenance page)
        cannot be told from the end of the list.

        Args:
            member_id: The member's UUID (ct parameter).
            since_date: If provided, stop when reaching blogs before this date.
            max_pages: Maximum pages to fetch per member.
            member_name: If provided, only yield blogs where author matches.
                The Sakurazaka list page sometimes includes "featured" blogs
                from other members - this filters them out.

        Yields:
            BlogEntry objects with id, title, published_at, url, images (thumbnail only).
            content will be empty - fetch with get_blog_detail() when needed.

        Raises:
            BlogListError: If a list page could not be read (after yielding the
                entries of the pages before it).
                Other exceptions pass through, see :class:`BaseBlogScraper`.
        """
        page = 0
        seen_ids: set[str] = set()
        # PY-MGR-05: apply the safety cap uniformly as a failsafe. It only clamps
        # the loop when the caller's max_pages exceeds it (i.e. an "unbounded"
        # full-history request); a bounded caller max_pages is honored exactly.
        effective_max = min(max_pages, MAX_PAGES_SAFETY_CAP)
        capped = max_pages > MAX_PAGES_SAFETY_CAP

        while page < effective_max:
            url = f"{self.base_url}/s/s46/diary/blog/list"
            params = {"ima": "0000", "ct": member_id, "page": page}

            html = await self._get_list_text(url, params, "blog_list_fetch_failed", member_id=member_id, page=page)
            soup = BeautifulSoup(html, "html.parser")

            # Find all blog entry boxes
            boxes = soup.select("li.box")

            if not boxes:
                logger.info(
                    "blog_list_page_without_entries",
                    member_id=member_id,
                    page=page,
                    yielded=len(seen_ids),
                    method="get_blogs_metadata",
                )
                break

            found_new = False
            for box in boxes:
                link = box.select_one('a[href*="/diary/detail/"]')
                if not link:
                    continue

                href = link.get("href", "")
                match = re.search(r"/diary/detail/(\d+)", href)
                if not match:
                    continue

                blog_id = match.group(1)
                if blog_id in seen_ids:
                    continue

                # Extract author name from list entry
                # Filter out "featured" blogs that don't belong to this member
                author_elem = box.select_one(".name")
                author_name = author_elem.get_text(strip=True) if author_elem else ""
                if member_name and author_name:
                    # Normalize spaces for comparison (full-width vs half-width)
                    normalized_author = author_name.replace(" ", "").replace("\u3000", "")
                    normalized_member = member_name.replace(" ", "").replace("\u3000", "")
                    if normalized_author != normalized_member:
                        # Blog belongs to different member, skip
                        logger.debug(
                            "skipping_featured_blog",
                            blog_id=blog_id,
                            expected=member_name,
                            actual=author_name,
                        )
                        continue

                seen_ids.add(blog_id)
                found_new = True

                # Parse date from list
                date_elem = box.select_one(".date")
                date_text = date_elem.get_text(strip=True) if date_elem else ""
                published_at = parse_jst_datetime(date_text)

                # PY-MGR-03: the Sakurazaka list date is date-only (midnight
                # JST), but the cursor is time-precision. Compare at day
                # granularity so a same-day newer blog is not skipped forever.
                if is_before_since_date(published_at, since_date):
                    return

                # Parse title from list
                title_elem = box.select_one(".title, .ttl, h3")
                title = title_elem.get_text(strip=True) if title_elem else ""

                # Extract blog thumbnail from CSS background-image on span.img
                # Sakurazaka stores thumbnails in style="background-image: url(...)"
                images: list[str] = []
                thumbnail_span = box.select_one("span.img")
                if thumbnail_span:
                    style = thumbnail_span.get("style", "")
                    bg_match = re.search(r'background-image:\s*url\(["\']?([^"\')\s]+)["\']?\)', style)
                    if bg_match:
                        images.append(self.normalize_url(bg_match.group(1)))

                blog_url = self.normalize_url(href)

                yield BlogEntry(
                    id=blog_id,
                    title=title,
                    content="",  # Empty - fetch with get_blog_detail() when needed
                    published_at=published_at,
                    url=blog_url,
                    images=images,
                    member_id=member_id,
                    member_name=author_name,
                )

            if not found_new:
                logger.info(
                    "blog_list_page_without_new_entries",
                    member_id=member_id,
                    page=page,
                    yielded=len(seen_ids),
                    method="get_blogs_metadata",
                )
                break

            page += 1
            await asyncio.sleep(PAGE_DELAY)

        # PY-MGR-05: if we exhausted the loop because the safety cap (not an
        # empty page) terminated pagination, warn so truncation is never silent.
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

        NOTE: This is SLOW - fetches full detail for each blog.
        For metadata sync, use get_blogs_metadata() instead.

        Two kinds of page that answered 200 end the listing: one without any
        ``li.box`` element (logged as ``blog_list_page_without_entries``), and one
        whose boxes hold no new post (logged as
        ``blog_list_page_without_new_entries``): no box has a post link, or every
        linked post was already listed.
        So a page served with 200 that is not a list page (a maintenance page)
        cannot be told from the end of the list.

        Args:
            member_id: The member's UUID (ct parameter).
            since_date: If provided, stop when reaching blogs before this date.
            skipped: Caller-owned list that gets one ``SkippedPost`` per listed post
                that is left out.

        Yields:
            BlogEntry objects for each blog post found.

        Raises:
            BlogListError: If a list page could not be read, or any page met a network
                error or a timeout (after yielding the entries before it).
                Other exceptions pass through, see :class:`BaseBlogScraper`.
        """
        page = 0
        seen_ids: set[str] = set()
        yielded = 0

        while page < MAX_PAGES_SAFETY_CAP:
            url = f"{self.base_url}/s/s46/diary/blog/list"
            params = {"ima": "0000", "ct": member_id, "page": page}

            html = await self._get_list_text(url, params, "blog_list_fetch_failed", member_id=member_id, page=page)
            soup = BeautifulSoup(html, "html.parser")

            # Find all blog entry boxes (specific to member's blog list)
            # Use li.box to avoid picking up unrelated blog links
            boxes = soup.select("li.box")

            if not boxes:
                logger.info(
                    "blog_list_page_without_entries",
                    member_id=member_id,
                    page=page,
                    yielded=yielded,
                    method="get_blogs",
                )
                break

            found_new = False
            for box in boxes:
                link = box.select_one('a[href*="/diary/detail/"]')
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
                found_new = True

                # Extract preview data from list for early date filtering
                date_elem = box.select_one(".date")
                date_text = date_elem.get_text(strip=True) if date_elem else ""

                # Check date filter early (from preview). PY-MGR-03: the list
                # date is date-only, so only early-stop on a strictly earlier
                # day; the exact time is re-checked below against the detail.
                if date_text and is_before_since_date(parse_jst_datetime(date_text), since_date):
                    return

                # Fetch full blog detail
                try:
                    entry = await self.get_blog_detail(blog_id)
                    entry.member_id = member_id

                    # Check date filter again with the actual (time-precision)
                    # date from the detail page — here a strict time compare
                    # is correct. A None date (unparseable, PY-MGR-04) is not
                    # treated as "before": yield it rather than truncating.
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

            if not found_new:
                logger.info(
                    "blog_list_page_without_new_entries",
                    member_id=member_id,
                    page=page,
                    yielded=yielded,
                    method="get_blogs",
                )
                break

            page += 1
            await asyncio.sleep(FULL_CONTENT_PAGE_DELAY)

        # PY-MGR-05: warn if the safety cap (not an empty page / date boundary)
        # terminated a full-history fetch so silent truncation is visible.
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
            member_id: Optional member ID (unused for Sakurazaka - direct URL access).

        Returns:
            A BlogEntry with full content.

        Raises:
            BlogGoneError: If the post was permanently removed (HTTP 404/410).
            BlogDetailError: If the page answered with another status than 200 or has no
                content element (a subclass of ``ValueError``).
        """
        # member_id is unused - Sakurazaka has direct detail URLs
        _ = member_id
        url = f"{self.base_url}/s/s46/diary/detail/{blog_id}"
        params = {"ima": "0000", "cd": "blog"}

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

        # Try og:meta tags first (most reliable)
        # og:title includes site suffix like "ブログ名 | 櫻坂46 メンバー名 公式ブログ"
        # Strip everything from the last " | " to get just the blog title
        title_meta = soup.select_one('meta[property="og:title"]')
        title = ""
        if title_meta:
            title = title_meta.get("content", "")
            if " | " in title:
                title = title.rsplit(" | ", 1)[0]
        else:
            # Fallback to page title structure
            title_elem = soup.select_one(".title, h1.title, h2.title")
            title = title_elem.get_text(strip=True) if title_elem else ""

        # Extract date — must use .blog-foot .date to get the footer date
        # with time (e.g. "2026/02/28 21:05"), NOT the calendar header .date
        # which only contains the day number (e.g. "28")
        date_elem = soup.select_one(".blog-foot .date")
        date_text = date_elem.get_text(strip=True) if date_elem else ""
        published_at = parse_jst_datetime(date_text)

        # Extract member name
        name_elem = soup.select_one(".name, .prof-name, .blog-name")
        member_name = name_elem.get_text(strip=True) if name_elem else ""

        # Extract content - try several possible selectors
        content_selectors = [
            ".box-article",
            ".blog-detail-txt",
            ".article-body",
            ".entry-content",
            "article .txt",
        ]

        content = ""
        images: list[str] = []

        for selector in content_selectors:
            content_elem = soup.select_one(selector)
            if content_elem:
                # Normalize URLs within the HTML content
                content = self.normalize_html_urls(str(content_elem))

                # Extract image URLs
                for img in content_elem.select("img"):
                    src = img.get("src", "")
                    if src:
                        images.append(self.normalize_url(src))
                break
        else:
            # E.g. a maintenance page: not an empty post, but one that was not read.
            logger.warning("blog_detail_content_missing", blog_id=blog_id)
            raise BlogDetailError(f"Blog {blog_id}: no content element in the page", 200, reason="unreadable")

        # Also check for og:image
        if not images:
            og_image = soup.select_one('meta[property="og:image"]')
            if og_image:
                img_url = og_image.get("content", "")
                if img_url:
                    images.append(self.normalize_url(img_url))

        return BlogEntry(
            id=blog_id,
            title=title,
            content=content,
            published_at=published_at,
            url=url,
            images=images,
            member_id="",
            member_name=member_name,
        )

    async def get_blog_detail_metadata(self, blog_id: str) -> tuple[str | None, datetime | None, str | None]:
        """Fetch authoritative metadata from a Sakurazaka blog detail page.

        Sakurazaka list pages have incomplete data: date-only (no time),
        no thumbnails, and possibly truncated titles. The detail page is
        the single source of truth for all blog metadata.

        Args:
            blog_id: The unique identifier of the blog post.

        Returns:
            Tuple of (thumbnail_url, published_at, title). Any may be None.
        """
        url = f"{self.base_url}/s/s46/diary/detail/{blog_id}"
        params = {"ima": "0000", "cd": "blog"}

        try:
            async with self.session.get(url, params=params) as resp:
                if resp.status != 200:
                    return None, None, None

                html = await resp.text()
                soup = BeautifulSoup(html, "html.parser")

                # Extract title from og:title (most reliable, full text)
                # og:title includes site suffix: "ブログ名 | 櫻坂46 メンバー名 公式ブログ"
                title = None
                title_meta = soup.select_one('meta[property="og:title"]')
                if title_meta:
                    raw_title = title_meta.get("content", "")
                    if raw_title and " | " in raw_title:
                        title = raw_title.rsplit(" | ", 1)[0] or None
                    else:
                        title = raw_title or None

                # Extract precise datetime — must use .blog-foot .date to get
                # the footer date with time (e.g. "2026/02/28 21:05"),
                # NOT the calendar header .date which only has the day number
                date_elem = soup.select_one(".blog-foot .date")
                date_text = date_elem.get_text(strip=True) if date_elem else ""
                published_at = parse_jst_datetime(date_text) if date_text else None

                # Extract thumbnail - try og:image first (most reliable)
                thumbnail = None
                og_image = soup.select_one('meta[property="og:image"]')
                if og_image:
                    img_url = og_image.get("content", "")
                    if img_url:
                        thumbnail = self.normalize_url(img_url)

                # Fallback: first image in content
                if not thumbnail:
                    content_elem = soup.select_one(".box-article, .blog-detail-txt, .article-body")
                    if content_elem:
                        img = content_elem.select_one("img")
                        if img:
                            src = img.get("src", "")
                            if src:
                                thumbnail = self.normalize_url(src)

                return thumbnail, published_at, title
        except Exception as e:
            logger.warning("get_blog_detail_metadata_failed", blog_id=blog_id, error=str(e))
            return None, None, None
