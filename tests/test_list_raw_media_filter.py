from __future__ import annotations

import copy
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from x_art_archiver.twitter_client import TwitterMediaClient, _parse_list_timeline_page


OWN = "https://pbs.twimg.com/media/own.jpg"
FOREIGN = "https://pbs.twimg.com/media/foreign.jpg"


def make_result(*, text="An illustration", photos=None, **legacy_fields):
    return {
        "rest_id": "100",
        "core": {"user_results": {"result": {"rest_id": "10"}}},
        "legacy": {
            "full_text": text,
            "entities": {"media": list(photos or [])},
            "extended_entities": {"media": list(photos or [])},
            **legacy_fields,
        },
    }


def make_entry(result, *, visibility=False):
    if visibility:
        result = {"__typename": "TweetWithVisibilityResults", "tweet": result}
    return {
        "entryId": "tweet-100",
        "content": {"itemContent": {"tweet_results": {"result": result}}},
    }


def make_media(url, *, source_status=None, source_user=None):
    item = {"media_url_https": url, "type": "photo"}
    if source_status is not None:
        item["source_status_id_str"] = source_status
    if source_user is not None:
        item["source_user_id_str"] = source_user
    return item


class RawListMediaFilterTests(unittest.TestCase):
    def parse(self, result, *, visibility=False, videos=None, animated=None):
        photos = result["legacy"]["extended_entities"]["media"]
        parsed = SimpleNamespace(
            id_str="100",
            url="https://x.com/artist/status/100",
            date=datetime(2026, 11, 26, tzinfo=timezone.utc),
            rawContent=result["legacy"]["full_text"],
            retweetedTweet=None,
            quotedTweet=None,
            media=SimpleNamespace(
                photos=[SimpleNamespace(url=p["media_url_https"]) for p in photos],
                videos=list(videos or []),
                animated=list(animated or []),
            ),
        )
        response = {"entries": [make_entry(result, visibility=visibility)]}
        before = copy.deepcopy(response)
        with patch("twscrape.models.parse_tweet", return_value=parsed):
            tweets = list(_parse_list_timeline_page(response))
        self.assertEqual(response, before, "The raw response must stay unchanged")
        self.assertEqual(len(tweets), 1, "Keep root timestamps for pagination")
        client = TwitterMediaClient.__new__(TwitterMediaClient)
        return client._tweet_media_candidates(
            tweets[0], username="artist", include_videos=True
        )

    def test_list_retweet_without_nested_object_is_filtered(self):
        result = make_result(
            text="RT @original: An illustration",
            photos=[make_media(FOREIGN, source_status="200", source_user="20")],
        )
        self.assertEqual(self.parse(result), [])

    def test_self_retweet_without_nested_object_is_filtered(self):
        result = make_result(
            text="RT @artist: An older illustration",
            photos=[make_media(OWN, source_status="200", source_user="10")],
        )
        self.assertEqual(self.parse(result), [])

    def test_explicit_retweet_id_filters_even_without_media_source(self):
        result = make_result(
            photos=[make_media(FOREIGN)], retweeted_status_id_str="200"
        )
        self.assertEqual(self.parse(result), [])

    def test_unavailable_retweet_result_filters_even_without_media_source(self):
        result = make_result(
            photos=[make_media(FOREIGN)],
            retweeted_status_result={"result": {"__typename": "TweetUnavailable"}},
        )
        self.assertEqual(self.parse(result), [])

    def test_quote_keeps_own_photos_without_nested_quote_object(self):
        result = make_result(
            photos=[
                make_media(OWN),
                make_media(FOREIGN, source_status="200", source_user="20"),
            ],
            is_quote_status=True,
        )
        self.assertEqual([x.source_url for x in self.parse(result)], [OWN])

    def test_reply_keeps_own_photo(self):
        result = make_result(
            photos=[make_media(OWN)], in_reply_to_status_id_str="200"
        )
        self.assertEqual([x.source_url for x in self.parse(result)], [OWN])

    def test_plain_rt_text_does_not_filter_original_photo(self):
        result = make_result(text="RT @someone: I painted this", photos=[make_media(OWN)])
        self.assertEqual([x.source_url for x in self.parse(result)], [OWN])

    def test_same_author_reused_media_without_retweet_is_preserved(self):
        result = make_result(
            photos=[make_media(OWN, source_status="200", source_user="10")]
        )
        self.assertEqual([x.source_url for x in self.parse(result)], [OWN])

    def test_current_tweet_media_source_is_preserved(self):
        result = make_result(photos=[make_media(OWN, source_status="100")])
        self.assertEqual([x.source_url for x in self.parse(result)], [OWN])

    def test_previous_edit_media_source_is_preserved(self):
        result = make_result(photos=[make_media(OWN, source_status="99")])
        result["edit_control"] = {"edit_tweet_ids": ["99", "100"]}
        self.assertEqual([x.source_url for x in self.parse(result)], [OWN])

    def test_foreign_status_without_source_user_is_filtered(self):
        result = make_result(photos=[make_media(FOREIGN, source_status="200")])
        self.assertEqual(self.parse(result), [])

    def test_foreign_source_user_without_status_is_filtered(self):
        result = make_result(photos=[make_media(FOREIGN, source_user="20")])
        self.assertEqual(self.parse(result), [])

    def test_source_metadata_in_entities_only_is_checked(self):
        result = make_result(photos=[make_media(FOREIGN)])
        result["legacy"]["entities"]["media"] = [
            make_media(FOREIGN, source_status="200", source_user="20")
        ]
        self.assertEqual(self.parse(result), [])

    def test_visibility_wrapper_is_checked(self):
        result = make_result(photos=[make_media(FOREIGN, source_status="200")])
        self.assertEqual(self.parse(result, visibility=True), [])

    def test_foreign_video_and_gif_are_filtered(self):
        result = make_result(photos=[make_media(FOREIGN, source_status="200")])
        result["legacy"]["extended_entities"]["media"][0]["type"] = "video"
        video = SimpleNamespace(
            thumbnailUrl=FOREIGN,
            variants=[SimpleNamespace(bitrate=1, url="https://video.twimg.com/foreign.mp4")],
        )
        animated = SimpleNamespace(
            thumbnailUrl=FOREIGN, videoUrl="https://video.twimg.com/foreign.gif.mp4"
        )
        self.assertEqual(self.parse(result, videos=[video], animated=[animated]), [])


if __name__ == "__main__":
    unittest.main()
