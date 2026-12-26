"""Testes unitários e de integração para EZTV Torrent Downloader."""

import tempfile
from pathlib import Path

from eztv_client import (
    EZTVClient,
    TorrentItem,
    _bencode,
    compute_torrent_info_hash,
    ensure_trackers_in_torrent,
    extract_show_name,
    filter_torrents,
    matches_open_filter,
    matches_prefix,
    sanitize_filename,
)


def test_prefix_matching():
    assert matches_prefix("The Curse Of Oak Island S14E02 720p WEB H264-JFF EZTV", "The Curse of Oak Island S14")
    assert matches_prefix("The.Curse.of.Oak.Island.S14E01.1080p.HEVC.x265-MeGusta[EZTVx.to].mkv", "The Curse of Oak Island S14")
    assert matches_prefix("The.Curse.of.Oak.Island.S01E23.720p.x265-MeGusta[EZTVx.to].mkv", "The curse of oak island S01E23")
    assert matches_prefix("The.Curse.of.Oak.Island.S01E02.720p-MeGusta.mkv", "The curse of oak island S1E2")
    assert matches_prefix("JoJos Bizarre Adventure 2012 S06E10", "JoJo's Bizarre Adventure 2012 S06")
    # Partial leading-zero prefix: S09E0 -> S09E01..S09E09 (not S09E10+)
    assert matches_prefix("The Curse Of Oak Island S09E01 720p", "The Curse of Oak Island S09E0")
    assert matches_prefix("The Curse Of Oak Island S09E09 1080p", "The Curse of Oak Island S09E0")
    assert not matches_prefix("The Curse Of Oak Island S09E10 1080p", "The Curse of Oak Island S09E0")
    assert not matches_prefix("The Curse Of Oak Island S09E11 1080p", "The Curse of Oak Island S09E0")
    # Digit boundary protection: S1 != S14 and S01E2 != S01E23
    assert not matches_prefix("The Curse Of Oak Island S14E02", "The Curse of Oak Island S1")
    assert not matches_prefix("The Curse Of Oak Island S01E23", "The Curse of Oak Island S01E2")
    assert not matches_prefix("The Curse Of Oak Island S01E23", "The Curse of Oak Island S1E2")
    # Exact season/episode matches
    assert matches_prefix("The Curse Of Oak Island S1E02", "The Curse of Oak Island S1")
    assert matches_prefix("The Curse Of Oak Island S1 1080p", "The Curse of Oak Island S1")
    print("[OK] test_prefix_matching")


def test_open_filter():
    items = [
        TorrentItem("1", "The Curse of Oak Island S14E01 1080p HEVC x265-MeGusta EZTV", "a.mkv", "h1", "", 100),
        TorrentItem("2", "The Curse of Oak Island S14E01 720p HEVC x265-MeGusta EZTV", "b.mkv", "h2", "", 90),
        TorrentItem("3", "The Curse of Oak Island S14E01 XviD-AFG EZTV", "c.avi", "h3", "", 80),
    ]
    assert len(filter_torrents(items, open_filter="MeGusta")) == 2
    assert len(filter_torrents(items, open_filter="megusta 1080p")) == 1
    assert len(filter_torrents(items, open_filter="AFG")) == 1
    assert len(filter_torrents(items, open_filter="")) == 3
    assert matches_open_filter(items[0], "MEGUSTA")
    assert not matches_open_filter(items[2], "MeGusta")
    print("[OK] test_open_filter")


def test_extract_show_name():
    assert extract_show_name("The Curse of Oak Island S14") == "The Curse of Oak Island"
    assert extract_show_name("The curse of oak island S01E23") == "The curse of oak island"
    assert extract_show_name("Black.Clover.S02E08") == "Black Clover"
    assert extract_show_name("Severance Season 2") == "Severance"
    print("[OK] test_extract_show_name")


def test_bencode_tracker_injection():
    fake_info = {b"length": 12345, b"name": b"sample.mkv", b"piece length": 16384, b"pieces": b"0" * 20}
    raw_torrent = _bencode({b"comment": b"test", b"info": fake_info})
    orig_hash = compute_torrent_info_hash(raw_torrent)
    assert orig_hash is not None

    magnet = (
        f"magnet:?xt=urn:btih:{orig_hash}"
        "&tr=udp%3A%2F%2Ftracker.opentrackr.org%3A1337%2Fannounce"
        "&tr=udp%3A%2F%2Fopen.stealth.si%3A80%2Fannounce"
    )
    updated = ensure_trackers_in_torrent(raw_torrent, magnet)
    assert b"8:announce" in updated
    assert b"13:announce-list" in updated
    assert compute_torrent_info_hash(updated) == orig_hash
    print("[OK] test_bencode_tracker_injection")


def test_sanitize_filename():
    fn = sanitize_filename("The Curse Of Oak Island S14E02 720p WEB H264-JFF[EZTVx.to].mkv")
    assert fn == "The Curse Of Oak Island S14E02 720p WEB H264-JFF[EZTVx.to].torrent"
    assert sanitize_filename("Show: S01E01? EZTV") == "Show_ S01E01_.torrent"
    print("[OK] test_sanitize_filename")


def test_live_episode_and_open_filter():
    logs = []
    client = EZTVClient(log_callback=logs.append)

    # 1. Exact episode + open filter "MeGusta"
    results = client.search_prefix("The Curse of Oak Island S14E01", open_filter="MeGusta")
    assert len(results) > 0, f"Expected MeGusta results for Oak Island S14E01, logs={logs}"
    for r in results:
        assert "megusta" in f"{r.title} {r.filename}".lower(), f"Unexpected non-MeGusta item: {r.title}"
        assert "s14e01" in r.title.lower(), f"Unexpected episode: {r.title}"
    print(f"  S14E01 + MeGusta -> {len(results)} match(es), latest: {results[0].title}")

    # 2. Deep pagination & full season without premature cutoff (e.g. FBI S07 includes E01..E22)
    s07_results = client.search_prefix("FBI S07")
    s07_eps = {r.episode_code for r in s07_results}
    assert "S07E01" in s07_eps, f"Expected S07E01 in FBI S07 results, got eps={sorted(s07_eps)}"
    assert any(ep >= "S07E11" for ep in s07_eps), f"Expected S07E11+ in FBI S07 results, got eps={sorted(s07_eps)}"
    print(f"  FBI S07 (full season) -> {len(s07_results)} match(es), eps range: {min(s07_eps)}..{max(s07_eps)}")

    # 3. Partial zero-leading episode prefix: S07E0 -> E01..E09 only
    s07e0_results = client.search_prefix("FBI S07E0")
    assert len(s07e0_results) > 0, "Expected matches for FBI S07E0"
    for r in s07e0_results:
        assert r.episode_code.startswith("S07E0") and r.episode_code != "S07E00", f"Unexpected ep: {r.episode_code}"
    print(f"  FBI S07E0 -> {len(s07e0_results)} match(es), eps: {sorted({r.episode_code for r in s07e0_results})}")

    # 4. Verify real .torrent download for MeGusta match
    latest = results[0]
    with tempfile.TemporaryDirectory() as tmp:
        saved = client.download_torrent_file(latest, dest_dir=Path(tmp))
        assert saved.exists()
        raw = saved.read_bytes()
        computed = compute_torrent_info_hash(raw)
        assert computed == latest.info_hash.lower()
        print(f"  Downloaded & verified: {saved.name} ({len(raw)} bytes, sha1={computed})")
    print("[OK] test_live_episode_and_open_filter")


if __name__ == "__main__":
    test_prefix_matching()
    test_open_filter()
    test_extract_show_name()
    test_bencode_tracker_injection()
    test_sanitize_filename()
    test_live_episode_and_open_filter()
    print("\nALL TESTS PASSED!")
