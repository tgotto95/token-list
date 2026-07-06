#!/usr/bin/env python3
"""
meme_monitor — a self-hosted "Meme Alerts" bot.

Polls meme subreddits, ranks fresh posts by *velocity* (how fast they're
gaining upvotes) rather than raw score, dedupes reposts, and pushes an alert
for anything new that's climbing fast — the same core loop a paid meme-alert
service runs, minus the subscription.

The idea: memes that will "make it" spike early. Sorting Reddit's `rising`
and `new` feeds by upvotes-per-hour surfaces them before they hit the front
page, which is what makes an alert feel early.

Usage:
    python3 meme_monitor.py --once                # one pass, print to console
    python3 meme_monitor.py --loop                # poll forever
    python3 meme_monitor.py --once --dry-run      # rank + print, never notify
    python3 meme_monitor.py --loop --interval 300 # custom poll interval (s)

Secrets come from the environment (see .env / README):
    TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID   -> Telegram alerts
    NTFY_TOPIC                             -> ntfy.sh push (no account needed)

Tunables (subreddits, thresholds) live in config.toml — see config.example.toml.
"""
from __future__ import annotations

import argparse
import html
import os
import sqlite3
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

import requests

# tomllib is stdlib on 3.11+; fall back to a tiny default if no config present.
try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - only on <3.11
    tomllib = None  # type: ignore

# Perceptual hashing is optional. With it, the same meme reposted across subs
# (or lightly re-encoded) is collapsed to one alert. Without it we still dedupe
# by post id and image URL, which handles the common cases.
try:
    import imagehash  # type: ignore
    from PIL import Image  # type: ignore
    from io import BytesIO

    _HAS_PHASH = True
except ModuleNotFoundError:
    _HAS_PHASH = False


HERE = Path(__file__).resolve().parent
DEFAULT_DB = HERE / "seen.sqlite3"
DEFAULT_CONFIG = HERE / "config.toml"

# A descriptive User-Agent is required by Reddit; anonymous/blank UAs get 429'd.
USER_AGENT = "meme-monitor/0.1 (self-hosted meme alert bot)"

IMAGE_EXTS = (".jpg", ".jpeg", ".png", ".gif", ".webp")


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #
@dataclass
class Config:
    subreddits: list[str]
    feeds: list[str]            # e.g. ["rising", "new"]
    fetch_limit: int            # posts per feed per sub
    min_score: int             # ignore posts below this absolute score
    min_velocity: float        # upvotes/hour required to alert
    min_age_hours: float       # floor on age so a 2-upvote infant isn't "fast"
    max_age_hours: float       # ignore posts older than this (already peaked)
    phash_distance: int        # Hamming distance under which two images = dupe
    include_nsfw: bool

    @classmethod
    def load(cls, path: Path) -> "Config":
        data: dict = {}
        if path.exists() and tomllib is not None:
            with path.open("rb") as fh:
                data = tomllib.load(fh)
        src = data.get("sources", {})
        rank = data.get("ranking", {})
        return cls(
            subreddits=src.get(
                "subreddits",
                ["memes", "dankmemes", "MemeEconomy", "me_irl", "AdviceAnimals"],
            ),
            feeds=src.get("feeds", ["rising", "new"]),
            fetch_limit=int(src.get("fetch_limit", 50)),
            include_nsfw=bool(src.get("include_nsfw", False)),
            min_score=int(rank.get("min_score", 40)),
            min_velocity=float(rank.get("min_velocity", 40.0)),
            min_age_hours=float(rank.get("min_age_hours", 0.5)),
            max_age_hours=float(rank.get("max_age_hours", 18.0)),
            phash_distance=int(rank.get("phash_distance", 6)),
        )


# --------------------------------------------------------------------------- #
# Model
# --------------------------------------------------------------------------- #
@dataclass
class Post:
    id: str
    subreddit: str
    title: str
    score: int
    created_utc: float
    permalink: str      # reddit comments URL
    image_url: str | None

    @property
    def age_hours(self) -> float:
        now = datetime.now(timezone.utc).timestamp()
        return max((now - self.created_utc) / 3600.0, 0.0)

    def velocity(self, min_age_hours: float) -> float:
        """Upvotes per hour, with an age floor so brand-new posts don't spike."""
        return self.score / max(self.age_hours, min_age_hours)


# --------------------------------------------------------------------------- #
# Reddit source
# --------------------------------------------------------------------------- #
class RedditSource:
    def __init__(self, cfg: Config, session: requests.Session | None = None):
        self.cfg = cfg
        self.session = session or requests.Session()
        self.session.headers.update({"User-Agent": USER_AGENT})

    def fetch(self) -> list[Post]:
        posts: dict[str, Post] = {}
        for sub in self.cfg.subreddits:
            for feed in self.cfg.feeds:
                for post in self._fetch_feed(sub, feed):
                    # A post can appear in both rising and new; keep the higher score.
                    existing = posts.get(post.id)
                    if existing is None or post.score > existing.score:
                        posts[post.id] = post
        return list(posts.values())

    def _fetch_feed(self, sub: str, feed: str) -> Iterable[Post]:
        url = f"https://www.reddit.com/r/{sub}/{feed}.json"
        try:
            resp = self.session.get(
                url, params={"limit": self.cfg.fetch_limit}, timeout=15
            )
            resp.raise_for_status()
            children = resp.json().get("data", {}).get("children", [])
        except (requests.RequestException, ValueError) as exc:
            print(f"  [warn] r/{sub}/{feed}: {exc}", file=sys.stderr)
            return []
        out = []
        for child in children:
            post = self._parse(child.get("data", {}))
            if post is not None:
                out.append(post)
        return out

    def _parse(self, d: dict) -> Post | None:
        if not d or d.get("stickied") or d.get("pinned"):
            return None
        if d.get("over_18") and not self.cfg.include_nsfw:
            return None
        return Post(
            id=d["id"],
            subreddit=d.get("subreddit", "?"),
            title=d.get("title", "").strip(),
            score=int(d.get("score", 0)),
            created_utc=float(d.get("created_utc", 0.0)),
            permalink="https://www.reddit.com" + d.get("permalink", ""),
            image_url=self._extract_image(d),
        )

    @staticmethod
    def _extract_image(d: dict) -> str | None:
        url = d.get("url_overridden_by_dest") or d.get("url") or ""
        if url.lower().endswith(IMAGE_EXTS):
            return url
        # Fall back to Reddit's generated preview (URLs are HTML-escaped).
        try:
            source = d["preview"]["images"][0]["source"]["url"]
            return html.unescape(source)
        except (KeyError, IndexError, TypeError):
            return None


# --------------------------------------------------------------------------- #
# State / dedup
# --------------------------------------------------------------------------- #
class Store:
    """Remembers what we've already alerted on, across restarts."""

    def __init__(self, path: Path):
        self.conn = sqlite3.connect(path)
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS alerted (
                post_id    TEXT PRIMARY KEY,
                phash      TEXT,
                image_url  TEXT,
                alerted_at REAL
            )
            """
        )
        self.conn.commit()

    def already_alerted(self, post_id: str) -> bool:
        cur = self.conn.execute(
            "SELECT 1 FROM alerted WHERE post_id = ?", (post_id,)
        )
        return cur.fetchone() is not None

    def seen_image_url(self, image_url: str | None) -> bool:
        if not image_url:
            return False
        cur = self.conn.execute(
            "SELECT 1 FROM alerted WHERE image_url = ?", (image_url,)
        )
        return cur.fetchone() is not None

    def find_similar_phash(self, phash: str | None, max_distance: int) -> bool:
        """True if any prior alert's image is within Hamming distance."""
        if not phash:
            return False
        target = imagehash.hex_to_hash(phash)
        for (existing,) in self.conn.execute(
            "SELECT phash FROM alerted WHERE phash IS NOT NULL"
        ):
            if (target - imagehash.hex_to_hash(existing)) <= max_distance:
                return True
        return False

    def record(self, post: Post, phash: str | None) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO alerted VALUES (?, ?, ?, ?)",
            (post.id, phash, post.image_url, time.time()),
        )
        self.conn.commit()


def compute_phash(image_url: str | None, session: requests.Session) -> str | None:
    """Perceptual hash of a post image, or None if unavailable/unsupported."""
    if not _HAS_PHASH or not image_url:
        return None
    try:
        resp = session.get(image_url, timeout=15)
        resp.raise_for_status()
        img = Image.open(BytesIO(resp.content)).convert("RGB")
        return str(imagehash.phash(img))
    except Exception as exc:  # noqa: BLE001 - hashing is best-effort
        print(f"  [warn] phash failed for {image_url}: {exc}", file=sys.stderr)
        return None


# --------------------------------------------------------------------------- #
# Notifiers
# --------------------------------------------------------------------------- #
class Notifier:
    def send(self, post: Post, velocity: float) -> None:  # pragma: no cover
        raise NotImplementedError


class ConsoleNotifier(Notifier):
    def send(self, post: Post, velocity: float) -> None:
        print(
            f"  🔥 [{velocity:6.0f}/hr] r/{post.subreddit}  "
            f"{post.score} pts / {post.age_hours:.1f}h\n"
            f"     {post.title}\n"
            f"     {post.permalink}"
        )


class TelegramNotifier(Notifier):
    def __init__(self, token: str, chat_id: str, session: requests.Session):
        self.token = token
        self.chat_id = chat_id
        self.session = session

    def send(self, post: Post, velocity: float) -> None:
        caption = (
            f"🔥 {velocity:.0f} upvotes/hr on r/{post.subreddit}\n"
            f"{post.title}\n"
            f"{post.score} pts · {post.age_hours:.1f}h old\n"
            f"{post.permalink}"
        )
        base = f"https://api.telegram.org/bot{self.token}"
        try:
            if post.image_url:
                resp = self.session.post(
                    f"{base}/sendPhoto",
                    data={"chat_id": self.chat_id, "caption": caption,
                          "photo": post.image_url},
                    timeout=15,
                )
                if resp.ok:
                    return
                # Telegram can reject a remote image (bad type/size); fall back to text.
            self.session.post(
                f"{base}/sendMessage",
                data={"chat_id": self.chat_id, "text": caption,
                      "disable_web_page_preview": False},
                timeout=15,
            )
        except requests.RequestException as exc:
            print(f"  [warn] telegram send failed: {exc}", file=sys.stderr)


class NtfyNotifier(Notifier):
    """ntfy.sh — subscribe to a topic in the app, no account required."""

    def __init__(self, topic: str, session: requests.Session):
        self.url = f"https://ntfy.sh/{topic}"
        self.session = session

    def send(self, post: Post, velocity: float) -> None:
        headers = {
            "Title": f"{velocity:.0f}/hr · r/{post.subreddit}",
            "Click": post.permalink,
            "Tags": "fire",
        }
        if post.image_url:
            headers["Attach"] = post.image_url
        try:
            self.session.post(
                self.url,
                data=post.title.encode("utf-8"),
                headers=headers,
                timeout=15,
            )
        except requests.RequestException as exc:
            print(f"  [warn] ntfy send failed: {exc}", file=sys.stderr)


def build_notifiers(dry_run: bool, session: requests.Session) -> list[Notifier]:
    notifiers: list[Notifier] = [ConsoleNotifier()]
    if dry_run:
        return notifiers
    token = os.environ.get("TELEGRAM_BOT_TOKEN")
    chat = os.environ.get("TELEGRAM_CHAT_ID")
    if token and chat:
        notifiers.append(TelegramNotifier(token, chat, session))
    topic = os.environ.get("NTFY_TOPIC")
    if topic:
        notifiers.append(NtfyNotifier(topic, session))
    return notifiers


# --------------------------------------------------------------------------- #
# Core pass
# --------------------------------------------------------------------------- #
def run_once(cfg: Config, store: Store, notifiers: list[Notifier],
             session: requests.Session, dry_run: bool) -> int:
    source = RedditSource(cfg, session)
    posts = source.fetch()

    # Keep only fresh posts clearing the score/velocity/age bar, hottest first.
    candidates = [
        p for p in posts
        if p.score >= cfg.min_score
        and p.age_hours <= cfg.max_age_hours
        and p.velocity(cfg.min_age_hours) >= cfg.min_velocity
    ]
    candidates.sort(key=lambda p: p.velocity(cfg.min_age_hours), reverse=True)

    stamp = datetime.now(timezone.utc).strftime("%H:%M:%S")
    print(f"[{stamp}] fetched {len(posts)} posts, "
          f"{len(candidates)} clear the bar")

    alerts = 0
    for post in candidates:
        if store.already_alerted(post.id) or store.seen_image_url(post.image_url):
            continue
        phash = compute_phash(post.image_url, session)
        if store.find_similar_phash(phash, cfg.phash_distance):
            continue  # same meme, different post — already alerted

        velocity = post.velocity(cfg.min_age_hours)
        for n in notifiers:
            n.send(post, velocity)
        if not dry_run:
            store.record(post, phash)
        alerts += 1

    return alerts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Self-hosted meme alerts.")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true",
                      help="run a single pass and exit (default)")
    mode.add_argument("--loop", action="store_true",
                      help="poll forever on --interval")
    parser.add_argument("--interval", type=int, default=300,
                        help="seconds between polls in --loop mode (default 300)")
    parser.add_argument("--dry-run", action="store_true",
                        help="rank and print, but never notify or persist state")
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    parser.add_argument("--db", type=Path, default=DEFAULT_DB)
    args = parser.parse_args(argv)

    cfg = Config.load(args.config)
    if not _HAS_PHASH:
        print("[info] Pillow/imagehash not installed — image-dedup falls back "
              "to post-id + URL. `pip install -r requirements.txt` to enable.",
              file=sys.stderr)

    session = requests.Session()
    session.headers.update({"User-Agent": USER_AGENT})
    # In --dry-run we don't want to persist alert state, so use an in-memory DB.
    store = Store(Path(":memory:") if args.dry_run else args.db)
    notifiers = build_notifiers(args.dry_run, session)

    if args.loop:
        print(f"Polling {len(cfg.subreddits)} subs every {args.interval}s. "
              f"Ctrl-C to stop.")
        try:
            while True:
                sent = run_once(cfg, store, notifiers, session, args.dry_run)
                print(f"  -> {sent} new alert(s)")
                time.sleep(args.interval)
        except KeyboardInterrupt:
            print("\nStopped.")
            return 0

    sent = run_once(cfg, store, notifiers, session, args.dry_run)
    print(f"-> {sent} new alert(s)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
