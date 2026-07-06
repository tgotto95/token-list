"""
Offline tests for the ranking + dedup logic — no network required.

Run: python3 test_meme_monitor.py
"""
import sqlite3
import time
from pathlib import Path

import meme_monitor as mm


def make_post(pid, score, age_hours, image_url=None):
    return mm.Post(
        id=pid,
        subreddit="memes",
        title=f"post {pid}",
        score=score,
        created_utc=time.time() - age_hours * 3600,
        permalink=f"https://reddit.com/{pid}",
        image_url=image_url,
    )


def test_velocity_prefers_fast_climbers():
    slow = make_post("a", score=1000, age_hours=40)   # big but old -> 25/hr
    fast = make_post("b", score=300, age_hours=2)      # smaller but 150/hr
    assert fast.velocity(0.5) > slow.velocity(0.5)


def test_age_floor_caps_infant_spikes():
    # 5 upvotes at 1 minute old would be 300/hr without the floor; the 0.5h
    # floor keeps it at 10/hr so brand-new noise doesn't dominate.
    infant = make_post("c", score=5, age_hours=1 / 60)
    assert infant.velocity(0.5) == 5 / 0.5


def test_store_dedupes_by_id_and_url():
    store = mm.Store(Path(":memory:"))
    p = make_post("d", 100, 1, image_url="http://img/x.jpg")
    assert not store.already_alerted("d")
    store.record(p, phash=None)
    assert store.already_alerted("d")
    # A different post id but same image URL is still a dupe.
    assert store.seen_image_url("http://img/x.jpg")
    assert not store.seen_image_url("http://img/other.jpg")


def test_candidate_filtering_matches_thresholds():
    cfg = mm.Config.load(Path("does-not-exist.toml"))  # defaults
    cfg.min_score = 40
    cfg.min_velocity = 40.0
    cfg.max_age_hours = 18.0

    posts = [
        make_post("keep", score=300, age_hours=2),     # 150/hr, fresh -> keep
        make_post("lowscore", score=10, age_hours=1),   # below min_score
        make_post("stale", score=5000, age_hours=40),   # too old
        make_post("slow", score=45, age_hours=10),       # 4.5/hr -> too slow
    ]
    kept = [
        p for p in posts
        if p.score >= cfg.min_score
        and p.age_hours <= cfg.max_age_hours
        and p.velocity(cfg.min_age_hours) >= cfg.min_velocity
    ]
    assert [p.id for p in kept] == ["keep"]


def test_config_defaults_load_without_file():
    cfg = mm.Config.load(Path("nope.toml"))
    assert "memes" in cfg.subreddits
    assert cfg.min_velocity > 0
    assert "rising" in cfg.feeds


if __name__ == "__main__":
    failures = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            try:
                fn()
                print(f"PASS {name}")
            except AssertionError as exc:
                failures += 1
                print(f"FAIL {name}: {exc}")
    print(f"\n{'all passed' if not failures else f'{failures} failed'}")
    raise SystemExit(1 if failures else 0)
