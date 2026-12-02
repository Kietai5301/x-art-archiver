"""Heuristic scoring to triage followed accounts as likely artists.

The score is only used to sort/triage candidates for human review — it never
auto-decides. Low scores are not hidden; a sparse bio does not mean "not an
artist", it just ranks lower.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from urllib.parse import urlparse

# Bio keywords that strongly suggest an art account (lowercased, multilingual).
ART_KEYWORDS: tuple[str, ...] = (
    "artist", "illustrator", "illustration", "illust", "commission", "comms",
    "drawing", "painter", "fanart", "artwork", "doodle", "sketch", "concept art",
    "character design", "mangaka",
    # Japanese
    "絵", "絵描き", "お絵描き", "イラスト", "イラストレーター", "漫画", "まんが", "描き", "創作",
    # Chinese
    "绘", "画师", "插画", "约稿", "创作", "厨", "画手",
    # Korean
    "그림", "일러스트", "작가",
)

# Domains in the bio/profile links that almost always mean an artist.
ART_LINK_DOMAINS: tuple[str, ...] = (
    "pixiv.net", "skeb.jp", "fanbox.cc", "fantia.jp", "artstation.com",
    "deviantart.com", "booth.pm", "gumroad.com", "ko-fi.com", "patreon.com",
    "misskey.art", "weasyl.com", "newgrouns.com", "newgrounds.com",
    "tumblr.com", "lit.link", "potofu.me", "marshmallow-qa.com", "foriio.com",
    "galleria.emotionflow.com",
)


@dataclass(frozen=True)
class CandidateSignals:
    score: int
    matched_keywords: list[str]
    art_links: list[str]
    media_ratio: float

    def to_json(self) -> str:
        return json.dumps(
            {
                "matched_keywords": self.matched_keywords,
                "art_links": self.art_links,
                "media_ratio": round(self.media_ratio, 3),
            },
            ensure_ascii=False,
        )


def _domain(url: str) -> str:
    try:
        host = urlparse(url if "://" in url else f"http://{url}").netloc.lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def score_candidate(
    *,
    bio: str | None,
    links: list[str] | None,
    media_count: int,
    statuses_count: int,
) -> CandidateSignals:
    bio_l = (bio or "").lower()
    matched = [kw for kw in ART_KEYWORDS if kw in bio_l]

    art_links: list[str] = []
    for url in links or []:
        host = _domain(url)
        if any(host == d or host.endswith("." + d) for d in ART_LINK_DOMAINS):
            art_links.append(url)

    ratio = (media_count / statuses_count) if statuses_count > 0 else 0.0

    score = 0
    if art_links:
        score += 50
    # Keywords: up to 30 (15 each for the first two distinct hits).
    score += min(2, len(matched)) * 15
    # Absolute media volume.
    if media_count >= 200:
        score += 15
    elif media_count >= 50:
        score += 8
    # Image-heavy timelines.
    if ratio >= 0.5:
        score += 15
    elif ratio >= 0.3:
        score += 8

    return CandidateSignals(
        score=min(score, 100),
        matched_keywords=matched,
        art_links=art_links,
        media_ratio=ratio,
    )
