from __future__ import annotations

import unittest
from datetime import datetime, timezone
from types import SimpleNamespace

from x_art_archiver.twitter_client import (
    TwitterMediaClient,
    _extract_bottom_cursor,
    _patch_twscrape_module_pagination,
    _patch_twscrape_xclid_source_url,
)


def photo(url: str):
    return SimpleNamespace(url=url)


def media(*, photos=None, videos=None, animated=None):
    return SimpleNamespace(
        photos=list(photos or []),
        videos=list(videos or []),
        animated=list(animated or []),
    )


def tweet(tweet_id: str, media_obj, *, quoted=None, retweeted=None):
    return SimpleNamespace(
        id_str=tweet_id,
        url=f"https://x.com/artist/status/{tweet_id}",
        date=datetime(2026, 1, 1, tzinfo=timezone.utc),
        media=media_obj,
        quotedTweet=quoted,
        retweetedTweet=retweeted,
    )


class TwitterClientMediaFilterTests(unittest.TestCase):
    def setUp(self):
        self.client = TwitterMediaClient.__new__(TwitterMediaClient)

    def test_quote_tweet_keeps_artist_attached_media_and_skips_quoted_media(self):
        quoted = tweet(
            "200",
            media(photos=[photo("https://pbs.twimg.com/media/quoted.jpg")]),
        )
        item = tweet(
            "100",
            media(
                photos=[
                    photo("https://pbs.twimg.com/media/artist.jpg"),
                    photo("https://pbs.twimg.com/media/quoted.jpg"),
                ]
            ),
            quoted=quoted,
        )

        candidates = self.client._tweet_media_candidates(
            item,
            username="artist",
            include_videos=False,
        )

        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].source_url, "https://pbs.twimg.com/media/artist.jpg")
        self.assertEqual(candidates[0].tweet_id, "100")

    def test_plain_retweet_media_is_not_downloaded_as_artist_media(self):
        original = tweet(
            "200",
            media(photos=[photo("https://pbs.twimg.com/media/original.jpg")]),
        )
        item = tweet(
            "100",
            media(photos=[photo("https://pbs.twimg.com/media/original.jpg")]),
            retweeted=original,
        )

        candidates = self.client._tweet_media_candidates(
            item,
            username="artist",
            include_videos=False,
        )

        self.assertEqual(candidates, [])

    def test_extract_bottom_cursor_from_multiple_shapes(self):
        self.assertEqual(
            _extract_bottom_cursor(
                {
                    "entries": [
                        {"entryId": "cursor-top", "content": {"cursorType": "Top", "value": "top"}},
                        {"entryId": "cursor-bottom", "content": {"cursorType": "Bottom", "value": "bottom"}},
                    ]
                }
            ),
            "bottom",
        )
        self.assertEqual(_extract_bottom_cursor({"slice_info": {"next_cursor": "next"}}), "next")


class TwscrapeModulePaginationPatchTests(unittest.TestCase):
    """Regression guard for the UserMedia 'only one page' bug.

    Continuation pages of UserMedia deliver tweets via
    TimelineAddToModule.moduleItems instead of top-level ``entries``. twscrape's
    own end-detection ignored ``moduleItems`` and stopped after the first page;
    the patch must make those pages count as non-empty so pagination continues.
    """

    def test_module_items_continuation_page_is_not_empty(self):
        _patch_twscrape_module_pagination()
        try:
            from twscrape.api import API
        except ImportError:
            self.skipTest("twscrape not installed")

        dummy = object.__new__(API)

        first_page = {
            "instructions": [
                {
                    "type": "TimelineAddEntries",
                    "entries": [
                        {
                            "entryId": "profile-grid-0",
                            "content": {
                                "entryType": "TimelineTimelineModule",
                                "items": [{"entryId": "tweet-1"}],
                            },
                        },
                        {"entryId": "cursor-bottom-A", "content": {"cursorType": "Bottom", "value": "C1"}},
                    ],
                }
            ]
        }
        continuation_page = {
            "instructions": [
                {
                    "type": "TimelineAddToModule",
                    "moduleItems": [{"entryId": "tweet-2"}, {"entryId": "tweet-3"}],
                },
                {
                    "type": "TimelineReplaceEntry",
                    "entry": {"entryId": "cursor-bottom-B", "content": {"cursorType": "Bottom", "value": "C2"}},
                },
            ]
        }

        self.assertTrue(API._gql_entries(dummy, first_page))
        # Without the patch this would be empty and pagination would stop here.
        self.assertEqual(len(API._gql_entries(dummy, continuation_page)), 2)


class TwscrapeXClIdSourceUrlPatchTests(unittest.TestCase):
    """Regression guard for letting twscrape 0.19's upstream xclid fix win."""

    def test_create_is_not_repointed_on_twscrape_019(self):
        try:
            from twscrape import xclid
        except ImportError:
            self.skipTest("twscrape not installed")
        import inspect

        before = inspect.getsource(xclid.XClIdGen.create)
        _patch_twscrape_xclid_source_url()
        _patch_twscrape_xclid_source_url()  # idempotent

        after = inspect.getsource(xclid.XClIdGen.create)
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
