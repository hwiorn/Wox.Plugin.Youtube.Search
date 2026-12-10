import asyncio
from collections import OrderedDict
from datetime import datetime
import json
import platform
import re
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple
import webbrowser

import httpx
from wox_plugin import (
    ActionContext,
    Context,
    Plugin,
    PluginInitParams,
    PublicAPI,
    Query,
    Result,
    ResultAction,
    WoxImage,
    WoxImageType,
    WoxPreview,
    WoxPreviewType,
)

# Constants inspired by youtube-unofficial (https://github.com/Tatsh/youtube-unofficial)
USER_AGENT = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
INNERTUBE_SEARCH_URL = "https://www.youtube.com/youtubei/v1/search?prettyPrint=false"
YOUTUBE_WEB_SEARCH_URL = "https://www.youtube.com/results"
YOUTUBE_VIDEO_FILTER_PARAM = "EgIQAQ%3D%3D"  # Filter results to videos only
INNERTUBE_CLIENT_CONTEXT = {
    "client": {
        "clientName": "WEB",
        "clientVersion": "2.20250101.00.00",
        "hl": "ko",
        "gl": "KR",
    }
}

# Quota protection & throttling defaults
MIN_QUERY_LENGTH = 2
CACHE_TTL_SECONDS = 300.0
CACHE_MAX_SIZE = 64
UNOFFICIAL_DEBOUNCE_SECONDS = 0.35
DATA_API_DEBOUNCE_SECONDS = 0.6
DATA_API_MIN_INTERVAL_SECONDS = 1.5
UNOFFICIAL_MIN_INTERVAL_SECONDS = 0.4
DATA_API_QUOTA_COOLDOWN_SECONDS = 3600.0
DEFAULT_MAX_RESULTS = 8


class QuotaExceededError(Exception):
    """Raised when YouTube Data API v3 quota or rate limit is exceeded."""


class YouTubeUnofficialSearcher:
    """Keyless YouTube video search referencing youtube-unofficial's InnerTube/ytInitialData patterns."""

    def __init__(self, timeout: float = 10.0) -> None:
        self.timeout = timeout

    @staticmethod
    def _extract_runs_text(obj: Any) -> str:
        """Extract concatenated text from YouTube renderer `runs` or `simpleText`."""
        if not isinstance(obj, dict):
            return ""
        if "simpleText" in obj and isinstance(obj["simpleText"], str):
            return obj["simpleText"].strip()
        runs = obj.get("runs")
        if isinstance(runs, list):
            return "".join(str(part.get("text", "")) for part in runs if isinstance(part, dict)).strip()
        return ""

    @classmethod
    def parse_search_data(cls, data: Dict[str, Any], max_results: int) -> List[Dict[str, str]]:
        """Parse videoRenderer entries from InnerTube JSON or ytInitialData."""
        sections = (
            data.get("contents", {})
            .get("twoColumnSearchResultsRenderer", {})
            .get("primaryContents", {})
            .get("sectionListRenderer", {})
            .get("contents", [])
        )
        videos: List[Dict[str, str]] = []
        seen_ids: set[str] = set()

        for section in sections:
            if not isinstance(section, dict):
                continue
            items = section.get("itemSectionRenderer", {}).get("contents", [])
            if not isinstance(items, list):
                continue

            for item in items:
                if not isinstance(item, dict):
                    continue
                renderer = item.get("videoRenderer")
                if not isinstance(renderer, dict):
                    continue

                video_id = str(renderer.get("videoId", "")).strip()
                if not video_id or video_id in seen_ids:
                    continue
                seen_ids.add(video_id)

                title = cls._extract_runs_text(renderer.get("title")) or "Untitled"
                channel = cls._extract_runs_text(renderer.get("ownerText")) or cls._extract_runs_text(renderer.get("longBylineText"))
                views = cls._extract_runs_text(renderer.get("viewCountText")) or cls._extract_runs_text(renderer.get("shortViewCountText"))
                duration = cls._extract_runs_text(renderer.get("lengthText"))
                published = cls._extract_runs_text(renderer.get("publishedTimeText"))

                description = cls._extract_runs_text(renderer.get("descriptionSnippet"))
                if not description:
                    detailed = renderer.get("detailedMetadataSnippets", [])
                    if isinstance(detailed, list) and detailed:
                        description = cls._extract_runs_text(detailed[0].get("snippetText"))

                thumbnails = renderer.get("thumbnail", {}).get("thumbnails", [])
                thumbnail_url = ""
                if isinstance(thumbnails, list) and thumbnails:
                    last_thumb = thumbnails[-1]
                    if isinstance(last_thumb, dict):
                        thumbnail_url = str(last_thumb.get("url", ""))

                videos.append(
                    {
                        "video_id": video_id,
                        "title": title,
                        "channel": channel,
                        "views": views,
                        "duration": duration,
                        "published": published,
                        "description": description,
                        "thumbnail": thumbnail_url,
                        "source": "unofficial",
                    }
                )
                if len(videos) >= max_results:
                    return videos

        return videos

    @staticmethod
    def extract_yt_initial_data(html: str) -> Optional[Dict[str, Any]]:
        """Extract `ytInitialData` JSON blob from YouTube search HTML."""
        patterns = (
            r"var\s+ytInitialData\s*=\s*(\{.*?\});\s*</script>",
            r"window\[[\"']ytInitialData[\"']\]\s*=\s*(\{.*?\});",
        )
        for pattern in patterns:
            match = re.search(pattern, html, re.DOTALL)
            if match:
                try:
                    parsed = json.loads(match.group(1))
                    if isinstance(parsed, dict):
                        return parsed
                except json.JSONDecodeError:
                    continue
        return None

    async def search(self, query: str, max_results: int = DEFAULT_MAX_RESULTS) -> List[Dict[str, str]]:
        """Search YouTube without an API key using InnerTube with HTML ytInitialData fallback."""
        headers = {
            "User-Agent": USER_AGENT,
            "Origin": "https://www.youtube.com",
            "Referer": "https://www.youtube.com/",
            "Accept-Language": "ko-KR,ko;q=0.9,en-US;q=0.8,en;q=0.7",
        }

        async with httpx.AsyncClient(timeout=self.timeout, follow_redirects=True) as client:
            # 1) Primary: InnerTube /youtubei/v1/search
            try:
                payload = {
                    "context": INNERTUBE_CLIENT_CONTEXT,
                    "query": query,
                    "params": YOUTUBE_VIDEO_FILTER_PARAM,
                }
                response = await client.post(
                    INNERTUBE_SEARCH_URL,
                    json=payload,
                    headers={**headers, "Content-Type": "application/json"},
                )
                response.raise_for_status()
                videos = self.parse_search_data(response.json(), max_results)
                if videos:
                    return videos
            except (httpx.HTTPError, ValueError):
                pass

            # 2) Fallback: YouTube web search HTML + ytInitialData
            web_response = await client.get(
                YOUTUBE_WEB_SEARCH_URL,
                params={"search_query": query, "sp": YOUTUBE_VIDEO_FILTER_PARAM},
                headers=headers,
            )
            web_response.raise_for_status()
            initial_data = self.extract_yt_initial_data(web_response.text)
            if not initial_data:
                return []
            return self.parse_search_data(initial_data, max_results)


class YouTubeSearchPlugin(Plugin):
    api: PublicAPI
    api_key: str
    search_mode: str
    max_results: int
    unofficial_debounce_seconds: float
    data_api_debounce_seconds: float
    unofficial_searcher: YouTubeUnofficialSearcher
    _cache: "OrderedDict[str, Tuple[float, List[Dict[str, str]]]]"
    _query_seq: int
    _last_data_api_request_at: float
    _last_unofficial_request_at: float
    _data_api_disabled_until: float

    async def init(self, ctx: Context, init_params: PluginInitParams) -> None:
        self.api = init_params.api
        self.api_key = ""
        self.search_mode = "auto"
        self.max_results = DEFAULT_MAX_RESULTS
        self.unofficial_debounce_seconds = UNOFFICIAL_DEBOUNCE_SECONDS
        self.data_api_debounce_seconds = DATA_API_DEBOUNCE_SECONDS
        self.unofficial_searcher = YouTubeUnofficialSearcher(timeout=10.0)
        self._cache = OrderedDict()
        self._query_seq = 0
        self._last_data_api_request_at = 0.0
        self._last_unofficial_request_at = 0.0
        self._data_api_disabled_until = 0.0

        # Load YouTube API key from settings (optional)
        try:
            api_key = await self.api.get_setting(ctx, "youtube_api_key")
            self.api_key = api_key.strip() if api_key else ""
        except Exception:
            self.api_key = ""

        # Load search mode from settings
        try:
            mode = await self.api.get_setting(ctx, "search_mode")
            normalized = mode.strip().lower() if mode else "auto"
            if normalized in {"auto", "unofficial", "data_api"}:
                self.search_mode = normalized
        except Exception:
            self.search_mode = "auto"

    def _get_cached_results(self, normalized_query: str) -> Optional[List[Dict[str, str]]]:
        """Return cached video list if still within TTL."""
        entry = self._cache.get(normalized_query)
        if not entry:
            return None
        cached_at, items = entry
        if time.monotonic() - cached_at > CACHE_TTL_SECONDS:
            self._cache.pop(normalized_query, None)
            return None
        self._cache.move_to_end(normalized_query)
        return items

    def _set_cached_results(self, normalized_query: str, items: List[Dict[str, str]]) -> None:
        """Store search results in bounded LRU TTL cache."""
        self._cache[normalized_query] = (time.monotonic(), items)
        self._cache.move_to_end(normalized_query)
        while len(self._cache) > CACHE_MAX_SIZE:
            self._cache.popitem(last=False)

    async def _wait_for_turn(self, my_seq: int, debounce_seconds: float, last_request_at: float, min_interval: float) -> bool:
        """Debounce rapid typing and respect minimum request spacing without returning an error.

        Returns True if this query is still the latest and should proceed, False if superseded.
        """
        if debounce_seconds > 0:
            await asyncio.sleep(debounce_seconds)
            if self._query_seq != my_seq:
                return False

        elapsed = time.monotonic() - last_request_at
        if elapsed < min_interval:
            await asyncio.sleep(min_interval - elapsed)
            if self._query_seq != my_seq:
                return False

        return True

    def _format_duration(self, duration: str) -> str:
        """Convert ISO 8601 duration (PT1H2M10S) to readable format (1:02:10)."""
        if not duration:
            return ""

        match = re.match(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", duration)
        if not match:
            return duration

        hours, minutes, seconds = match.groups()
        hours_int = int(hours) if hours else 0
        minutes_int = int(minutes) if minutes else 0
        seconds_int = int(seconds) if seconds else 0

        if hours_int > 0:
            return f"{hours_int}:{minutes_int:02d}:{seconds_int:02d}"
        return f"{minutes_int}:{seconds_int:02d}"

    def _format_view_count(self, view_count: str) -> str:
        """Format view count to readable format (e.g., 1.2M views)."""
        try:
            count = int(view_count)
            if count >= 1_000_000_000:
                return f"{count / 1_000_000_000:.1f}B views"
            if count >= 1_000_000:
                return f"{count / 1_000_000:.1f}M views"
            if count >= 1_000:
                return f"{count / 1_000:.1f}K views"
            return f"{count} views"
        except (ValueError, TypeError):
            return view_count

    def _format_date(self, published_at: str) -> str:
        """Format ISO 8601 date to YYYY-MM-DD."""
        if not published_at:
            return ""
        try:
            dt = datetime.fromisoformat(published_at.replace("Z", "+00:00"))
            return dt.strftime("%Y-%m-%d")
        except Exception:
            return published_at[:10] if len(published_at) >= 10 else published_at

    async def _search_youtube_data_api(self, query: str) -> List[Dict[str, str]]:
        """Search YouTube using YouTube Data API v3 with quota error detection."""
        search_url = "https://www.googleapis.com/youtube/v3/search"
        search_params: Dict[str, Any] = {
            "part": "snippet",
            "q": query,
            "type": "video",
            "maxResults": self.max_results,
            "key": self.api_key,
        }

        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(search_url, params=search_params)

            if response.status_code in (403, 429):
                error_detail = ""
                try:
                    err_json = response.json()
                    error_detail = err_json.get("error", {}).get("message", "")
                except ValueError:
                    error_detail = response.text
                raise QuotaExceededError(error_detail or f"HTTP {response.status_code}")

            response.raise_for_status()
            search_data = response.json()
            items = search_data.get("items", [])
            if not items:
                return []

            video_ids = [item["id"]["videoId"] for item in items if "id" in item and "videoId" in item["id"]]
            if not video_ids:
                return []

            video_details: Dict[str, Any] = {}
            try:
                videos_url = "https://www.googleapis.com/youtube/v3/videos"
                videos_params = {
                    "part": "contentDetails,statistics",
                    "id": ",".join(video_ids),
                    "key": self.api_key,
                }
                videos_response = await client.get(videos_url, params=videos_params)
                if videos_response.status_code == 200:
                    for v_item in videos_response.json().get("items", []):
                        video_details[v_item["id"]] = v_item
            except httpx.HTTPError:
                pass

            results: List[Dict[str, str]] = []
            for item in items:
                video_id = item.get("id", {}).get("videoId", "")
                if not video_id:
                    continue

                snippet = item.get("snippet", {})
                details = video_details.get(video_id, {})
                content_details = details.get("contentDetails", {})
                statistics = details.get("statistics", {})

                thumbnails = snippet.get("thumbnails", {})
                thumbnail_url = (
                    thumbnails.get("high", {}).get("url")
                    or thumbnails.get("medium", {}).get("url")
                    or thumbnails.get("default", {}).get("url", "")
                )

                results.append(
                    {
                        "video_id": video_id,
                        "title": snippet.get("title", "Untitled"),
                        "channel": snippet.get("channelTitle", ""),
                        "views": self._format_view_count(statistics.get("viewCount", "")),
                        "duration": self._format_duration(content_details.get("duration", "")),
                        "published": self._format_date(snippet.get("publishedAt", "")),
                        "description": snippet.get("description", ""),
                        "thumbnail": thumbnail_url,
                        "source": "data_api",
                    }
                )
            return results

    async def open_in_browser_action(self, ctx: Context, action_context: ActionContext) -> None:
        """Open the YouTube video in default browser."""
        url = action_context.context_data.get("url", "")
        if not url:
            await self.api.notify(ctx, "Error: Missing video URL")
            return

        try:
            webbrowser.open(url)
        except Exception as e:
            await self.api.notify(ctx, f"Error opening video: {str(e)}")

    async def copy_url_action(self, ctx: Context, action_context: ActionContext) -> None:
        """Copy the YouTube video URL to clipboard."""
        url = action_context.context_data.get("url", "")
        if not url:
            await self.api.notify(ctx, "Error: Missing video URL")
            return

        system = platform.system()
        try:
            if system == "Darwin":
                subprocess.run(["pbcopy"], input=url.encode(), check=True)
            elif system == "Linux":
                try:
                    subprocess.run(["xclip", "-selection", "clipboard"], input=url.encode(), check=True)
                except FileNotFoundError:
                    subprocess.run(["xsel", "--clipboard", "--input"], input=url.encode(), check=True)
            elif system == "Windows":
                subprocess.run(["clip"], input=url.encode(), check=True)

            await self.api.notify(ctx, "Video URL copied to clipboard")
        except Exception as e:
            await self.api.notify(ctx, f"Failed to copy URL: {str(e)}")

    async def copy_video_id_action(self, ctx: Context, action_context: ActionContext) -> None:
        """Copy the YouTube video ID to clipboard."""
        video_id = action_context.context_data.get("video_id", "")
        if not video_id:
            await self.api.notify(ctx, "Error: Missing video ID")
            return

        system = platform.system()
        try:
            if system == "Darwin":
                subprocess.run(["pbcopy"], input=video_id.encode(), check=True)
            elif system == "Linux":
                try:
                    subprocess.run(["xclip", "-selection", "clipboard"], input=video_id.encode(), check=True)
                except FileNotFoundError:
                    subprocess.run(["xsel", "--clipboard", "--input"], input=video_id.encode(), check=True)
            elif system == "Windows":
                subprocess.run(["clip"], input=video_id.encode(), check=True)

            await self.api.notify(ctx, f"Video ID copied: {video_id}")
        except Exception as e:
            await self.api.notify(ctx, f"Failed to copy video ID: {str(e)}")

    def _build_wox_results(self, videos: List[Dict[str, str]], search_term: str) -> List[Result]:
        """Convert normalized video dictionaries into Wox Result objects."""
        results: List[Result] = []
        icon = WoxImage(image_type=WoxImageType.RELATIVE, image_data="image/app.png")

        for video in videos:
            video_id = video.get("video_id", "")
            if not video_id:
                continue

            title = video.get("title", "Untitled")
            channel = video.get("channel", "")
            views = video.get("views", "")
            duration = video.get("duration", "")
            published = video.get("published", "")
            description = video.get("description", "")
            thumbnail_url = video.get("thumbnail", "")
            video_url = f"https://www.youtube.com/watch?v={video_id}"

            subtitle_parts = [part for part in (channel, views, duration, published) if part]
            sub_title = " • ".join(subtitle_parts)

            preview_lines = [f"# {title}", ""]
            if thumbnail_url:
                preview_lines.append(f"![Thumbnail]({thumbnail_url})")
                preview_lines.append("")
            if description:
                preview_lines.append(description[:500])
                preview_lines.append("")
            preview_lines.append(f"**URL:** {video_url}")

            preview_properties: Dict[str, str] = {}
            if channel:
                preview_properties["Channel"] = channel
            if duration:
                preview_properties["Duration"] = duration
            if views:
                preview_properties["Views"] = views
            if published:
                preview_properties["Published"] = published
            preview_properties["Video ID"] = video_id

            preview = WoxPreview(
                preview_type=WoxPreviewType.MARKDOWN,
                preview_data="\n".join(preview_lines),
                preview_properties=preview_properties,
            )

            action_context_data = {
                "url": video_url,
                "video_id": video_id,
                "title": title,
            }
            actions = [
                ResultAction(
                    name="Open in Browser",
                    action=self.open_in_browser_action,
                    is_default=True,
                    context_data=action_context_data,
                ),
                ResultAction(
                    name="Copy URL",
                    action=self.copy_url_action,
                    context_data=action_context_data,
                ),
                ResultAction(
                    name="Copy Video ID",
                    action=self.copy_video_id_action,
                    context_data=action_context_data,
                ),
            ]

            results.append(
                Result(
                    title=title,
                    sub_title=sub_title,
                    icon=icon,
                    preview=preview,
                    actions=actions,
                )
            )

        if not results:
            results.append(
                Result(
                    title="No videos found",
                    sub_title=f"No YouTube videos found for: {search_term}",
                    icon=icon,
                )
            )
        return results

    async def query(self, ctx: Context, query: Query) -> List[Result]:
        search_term = query.search.strip() if query.search else ""
        icon = WoxImage(image_type=WoxImageType.RELATIVE, image_data="image/app.png")

        if not search_term:
            return []

        # Enforce minimum query length to avoid wasted requests/quota on 1-char typing
        if len(search_term) < MIN_QUERY_LENGTH:
            return [
                Result(
                    title=f"Type at least {MIN_QUERY_LENGTH} characters to search YouTube",
                    sub_title="Minimizes unnecessary searches and protects YouTube API quota",
                    icon=icon,
                )
            ]

        normalized_query = search_term.lower()

        # Check in-memory TTL cache first
        cached = self._get_cached_results(normalized_query)
        if cached is not None:
            return self._build_wox_results(cached, search_term)

        # If data_api mode is explicitly forced without a key, inform user
        if self.search_mode == "data_api" and not self.api_key:
            return [
                Result(
                    title="YouTube API Key not configured",
                    sub_title="Set youtube_api_key or switch search_mode to 'auto'/'unofficial' for keyless search",
                    icon=icon,
                )
            ]

        self._query_seq += 1
        my_seq = self._query_seq

        now = time.monotonic()
        use_data_api = self.search_mode == "data_api" or (
            self.search_mode == "auto" and bool(self.api_key) and now >= self._data_api_disabled_until
        )

        # Latest-query-wins async debounce so rapid typing never triggers intermediate requests
        should_proceed = await self._wait_for_turn(
            my_seq=my_seq,
            debounce_seconds=self.data_api_debounce_seconds if use_data_api else self.unofficial_debounce_seconds,
            last_request_at=self._last_data_api_request_at if use_data_api else self._last_unofficial_request_at,
            min_interval=DATA_API_MIN_INTERVAL_SECONDS if use_data_api else UNOFFICIAL_MIN_INTERVAL_SECONDS,
        )
        if not should_proceed:
            return []

        # Re-check cache after debounce wait in case another request populated it
        cached = self._get_cached_results(normalized_query)
        if cached is not None:
            return self._build_wox_results(cached, search_term)

        videos: Optional[List[Dict[str, str]]] = None

        if use_data_api:
            self._last_data_api_request_at = time.monotonic()
            try:
                videos = await self._search_youtube_data_api(search_term)
            except QuotaExceededError as e:
                self._data_api_disabled_until = time.monotonic() + DATA_API_QUOTA_COOLDOWN_SECONDS
                if self.search_mode == "data_api":
                    return [
                        Result(
                            title="YouTube Data API quota exceeded",
                            sub_title=f"{str(e)} (switch search_mode to 'auto' or 'unofficial' to search without quota)",
                            icon=icon,
                        )
                    ]
                # Automatic fallback to keyless unofficial search
                videos = None
            except Exception as e:
                if self.search_mode == "data_api":
                    return [
                        Result(
                            title="YouTube Data API error",
                            sub_title=str(e),
                            icon=icon,
                        )
                    ]
                videos = None

        # Keyless unofficial search (default when no API key, in 'unofficial' mode, or fallback on quota error)
        if videos is None:
            self._last_unofficial_request_at = time.monotonic()
            try:
                videos = await self.unofficial_searcher.search(search_term, max_results=self.max_results)
            except Exception as e:
                return [
                    Result(
                        title="YouTube search error",
                        sub_title=str(e),
                        icon=icon,
                    )
                ]

        self._set_cached_results(normalized_query, videos)
        if self._query_seq != my_seq:
            return []
        return self._build_wox_results(videos, search_term)


plugin = YouTubeSearchPlugin()
