import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from wox_plugin import ActionContext, Context, PluginInitParams, Query

from src.main import (
    QuotaExceededError,
    YouTubeSearchPlugin,
    YouTubeUnofficialSearcher,
)


SAMPLE_INNERTUBE_RESPONSE = {
    "contents": {
        "twoColumnSearchResultsRenderer": {
            "primaryContents": {
                "sectionListRenderer": {
                    "contents": [
                        {
                            "itemSectionRenderer": {
                                "contents": [
                                    {
                                        "videoRenderer": {
                                            "videoId": "abc123XYZ00",
                                            "title": {"runs": [{"text": "Python Async Tutorial"}]},
                                            "ownerText": {"runs": [{"text": "Dev Channel"}]},
                                            "viewCountText": {"simpleText": "123,456 views"},
                                            "lengthText": {"simpleText": "12:34"},
                                            "publishedTimeText": {"simpleText": "2 weeks ago"},
                                            "descriptionSnippet": {"runs": [{"text": "Learn asyncio quickly"}]},
                                            "thumbnail": {
                                                "thumbnails": [{"url": "https://i.ytimg.com/vi/abc123XYZ00/hqdefault.jpg"}]
                                            },
                                        }
                                    }
                                ]
                            }
                        }
                    ]
                }
            }
        }
    }
}


class TestYouTubeSearchPlugin(unittest.IsolatedAsyncioTestCase):
    async def _init_plugin(self, api_key: str = "", search_mode: str = "auto") -> YouTubeSearchPlugin:
        plugin = YouTubeSearchPlugin()
        api = MagicMock()
        api.notify = AsyncMock()
        api.log = AsyncMock()

        async def fake_get_setting(_ctx: Context, key: str) -> str:
            if key == "youtube_api_key":
                return api_key
            if key == "search_mode":
                return search_mode
            return ""

        api.get_setting = AsyncMock(side_effect=fake_get_setting)
        await plugin.init(Context.new(), PluginInitParams(api=api, plugin_directory="/tmp"))
        plugin.unofficial_debounce_seconds = 0.02
        plugin.data_api_debounce_seconds = 0.02
        return plugin

    async def test_min_query_length_blocks_short_queries(self) -> None:
        plugin = await self._init_plugin(api_key="", search_mode="auto")
        query = MagicMock(spec=Query)
        query.search = "a"

        with patch.object(plugin.unofficial_searcher, "search", new_callable=AsyncMock) as mock_search:
            results = await plugin.query(Context.new(), query)
            mock_search.assert_not_awaited()

        self.assertEqual(len(results), 1)
        self.assertIn("at least 2 characters", results[0].title)

    async def test_rapid_typing_debounces_and_runs_only_latest_query(self) -> None:
        plugin = await self._init_plugin(api_key="", search_mode="auto")
        plugin.unofficial_debounce_seconds = 0.05
        parsed_videos = YouTubeUnofficialSearcher.parse_search_data(SAMPLE_INNERTUBE_RESPONSE, max_results=8)

        q1 = MagicMock(spec=Query)
        q1.search = "py"
        q2 = MagicMock(spec=Query)
        q2.search = "python"

        with patch.object(plugin.unofficial_searcher, "search", new_callable=AsyncMock, return_value=parsed_videos) as mock_search:
            t1 = asyncio.create_task(plugin.query(Context.new(), q1))
            await asyncio.sleep(0.01)
            t2 = asyncio.create_task(plugin.query(Context.new(), q2))
            res1, res2 = await asyncio.gather(t1, t2)
            mock_search.assert_awaited_once_with("python", max_results=plugin.max_results)

        self.assertEqual(res1, [])
        self.assertEqual(len(res2), 1)
        self.assertEqual(res2[0].title, "Python Async Tutorial")

    async def test_keyless_unofficial_search_and_wox_0_0_97_actions(self) -> None:
        plugin = await self._init_plugin(api_key="", search_mode="auto")
        parsed_videos = YouTubeUnofficialSearcher.parse_search_data(SAMPLE_INNERTUBE_RESPONSE, max_results=8)
        self.assertEqual(len(parsed_videos), 1)
        self.assertEqual(parsed_videos[0]["video_id"], "abc123XYZ00")

        query = MagicMock(spec=Query)
        query.search = "python async"

        with patch.object(plugin.unofficial_searcher, "search", new_callable=AsyncMock, return_value=parsed_videos) as mock_search:
            results = await plugin.query(Context.new(), query)
            # Second identical query should hit TTL cache and not call network again
            cached_results = await plugin.query(Context.new(), query)
            mock_search.assert_awaited_once()

        self.assertEqual(len(results), 1)
        self.assertEqual(len(cached_results), 1)
        result = results[0]
        self.assertEqual(result.title, "Python Async Tutorial")
        self.assertEqual(len(result.actions), 3)
        expected_url = "https://www.youtube.com/watch?v=abc123XYZ00"
        self.assertEqual(result.actions[0].context_data["url"], expected_url)
        self.assertEqual(result.actions[2].context_data["video_id"], "abc123XYZ00")

        ctx = Context.new()
        action_ctx = ActionContext(result_id="", result_action_id="", context_data=result.actions[0].context_data)
        with patch("src.main.webbrowser.open") as mock_open:
            await plugin.open_in_browser_action(ctx, action_ctx)
            mock_open.assert_called_once_with(expected_url)

    async def test_data_api_quota_exceeded_falls_back_to_keyless_search(self) -> None:
        plugin = await self._init_plugin(api_key="fake-api-key", search_mode="auto")
        parsed_videos = YouTubeUnofficialSearcher.parse_search_data(SAMPLE_INNERTUBE_RESPONSE, max_results=8)

        query = MagicMock(spec=Query)
        query.search = "python"

        with (
            patch.object(plugin, "_search_youtube_data_api", new_callable=AsyncMock, side_effect=QuotaExceededError("quotaExceeded")) as mock_api,
            patch.object(plugin.unofficial_searcher, "search", new_callable=AsyncMock, return_value=parsed_videos) as mock_unofficial,
        ):
            results = await plugin.query(Context.new(), query)
            mock_api.assert_awaited_once()
            mock_unofficial.assert_awaited_once()

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].title, "Python Async Tutorial")
        # Circuit breaker should now disable Data API for subsequent queries
        self.assertGreater(plugin._data_api_disabled_until, 0.0)

    def test_extract_yt_initial_data_html_fallback(self) -> None:
        html = '<script>var ytInitialData = {"contents": {"ok": true}};</script>'
        extracted = YouTubeUnofficialSearcher.extract_yt_initial_data(html)
        self.assertEqual(extracted, {"contents": {"ok": True}})


if __name__ == "__main__":
    unittest.main()
