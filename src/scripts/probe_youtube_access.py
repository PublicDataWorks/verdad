#!/usr/bin/env python3
"""Read-only check that YouTube feeds and audio downloads still work from this machine (VER-521).

Repeats the September probe (VER-331) for each Texas channel:

1. GET the native feed for the uploads (UULF) and livestreams (UULV) playlists.
2. ``yt-dlp -J`` on the newest upload: are audio formats listed, is there an "original" track, or does YouTube
   answer with a bot check?
3. With ``--download``: fetch the first 60 seconds of the audio track that the feed downloader would pick
   (``FEED_AUDIO_FORMAT``) into a temporary directory, then delete it.

Writes nothing to Supabase or R2. Prints a markdown table to paste into VER-521, and exits 1 when any step failed.

Run it on the processing worker, where the downloader will run (it has node for yt-dlp's JS challenges):

    pip install 'yt-dlp[default]==2026.12.6'     # not in the image until the feed downloader PR lands
    python src/scripts/probe_youtube_access.py --download
"""

import argparse
import json
import os
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass, field

# Same three channels as src/scripts/backfill_sources.py
CHANNELS = [
    ("UCm8RLxPfpn7r6Nuu8lKnerQ", "VOZ Media"),
    ("UCkpysxVhIQGZ9lNJJ8iNvIw", "Telemundo 39 Dallas"),
    ("UCRE80_g2o9cF542U56GK3Rg", "Univision 41 San Antonio"),
]
FEED_URL = "https://www.youtube.com/feeds/videos.xml?playlist_id={prefix}{suffix}"
# Original-language track first: VOZ videos carry auto-dubs and YouTube marks the English dub as default (VER-331)
FEED_AUDIO_FORMAT = "bestaudio[format_note*=original]/bestaudio"
BOT_CHECK_TEXT = "confirm you"  # "Sign in to confirm you're not a bot" / "confirm you’re" (curly apostrophe)
TIMEOUT_S = 180


@dataclass
class ChannelResult:
    name: str
    uploads_feed: str = "-"
    livestreams_feed: str = "-"
    video_id: str | None = None
    metadata: str = "-"
    original_track: str = "-"
    download: str = "skipped"
    errors: list[str] = field(default_factory=list)


def yt_dlp_command():
    return [sys.executable, "-m", "yt_dlp", "--js-runtimes", "node", "--no-playlist", "--quiet", "--no-warnings"]


def fetch_feed(channel_id, prefix):
    url = FEED_URL.format(prefix=prefix, suffix=channel_id.removeprefix("UC"))
    request = urllib.request.Request(url, headers={"User-Agent": "verdad-feed-probe"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read().decode("utf-8", "replace")
            return response.status, body.count("<entry>"), first_video_id(body)
    except urllib.error.HTTPError as e:
        return e.code, 0, None
    except OSError as e:
        return f"error: {e}", 0, None


def first_video_id(feed_xml):
    start = feed_xml.find("<yt:videoId>")
    if start < 0:
        return None
    start += len("<yt:videoId>")
    return feed_xml[start : feed_xml.find("</yt:videoId>", start)]


def describe_failure(stderr):
    if BOT_CHECK_TEXT in stderr:
        return "bot check"
    lines = [line for line in stderr.strip().splitlines() if line.strip()]
    return lines[-1][:120] if lines else "failed"


def probe_metadata(video_id, workdir):
    command = yt_dlp_command() + ["-J", "--skip-download", f"https://www.youtube.com/watch?v={video_id}"]
    result = subprocess.run(command, capture_output=True, text=True, timeout=TIMEOUT_S)
    if result.returncode != 0:
        return None, describe_failure(result.stderr)
    info_path = os.path.join(workdir, f"{video_id}.info.json")
    with open(info_path, "w") as f:
        f.write(result.stdout)
    return json.loads(result.stdout), info_path


def audio_formats(info):
    return [f for f in info.get("formats", []) if f.get("acodec") not in (None, "none") and f.get("vcodec") == "none"]


def original_track(info):
    notes = {f.get("format_note") or "" for f in audio_formats(info)}
    originals = sorted(n for n in notes if "original" in n.lower())
    if originals:
        return originals[0]
    languages = {f.get("language") for f in audio_formats(info)}
    return "single track" if len(languages) <= 1 else f"no original among {sorted(map(str, languages))}"


def probe_download(info_path, workdir):
    output = os.path.join(workdir, "probe.%(ext)s")
    command = yt_dlp_command() + [
        "--load-info-json",
        info_path,
        "-f",
        FEED_AUDIO_FORMAT,
        "--download-sections",
        "*0-60",
        "-o",
        output,
    ]
    result = subprocess.run(command, capture_output=True, text=True, timeout=TIMEOUT_S)
    if result.returncode != 0:
        return describe_failure(result.stderr)
    files = [name for name in os.listdir(workdir) if name.startswith("probe.")]
    if not files:
        return "no file written"
    size = os.path.getsize(os.path.join(workdir, files[0]))
    return f"ok ({size // 1024} KB for 60 s)"


def probe_channel(channel_id, name, download):
    result = ChannelResult(name=name)
    status, count, video_id = fetch_feed(channel_id, "UULF")
    result.uploads_feed = f"{status}, {count} entries"
    live_status, live_count, _ = fetch_feed(channel_id, "UULV")
    result.livestreams_feed = f"{live_status}, {live_count} entries"
    if status != 200:
        result.errors.append("uploads feed")
    if live_status != 200:
        result.errors.append("livestreams feed")
    result.video_id = video_id
    if not video_id:
        result.errors.append("no video in uploads feed")
        return result

    with tempfile.TemporaryDirectory() as workdir:
        info, detail = probe_metadata(video_id, workdir)
        if info is None:
            result.metadata = detail
            result.errors.append("metadata")
            return result
        result.metadata = f"ok, {len(audio_formats(info))} audio formats"
        result.original_track = original_track(info)
        if download:
            result.download = probe_download(detail, workdir)
            if not result.download.startswith("ok"):
                result.errors.append("download")
    return result


def yt_dlp_version():
    result = subprocess.run([sys.executable, "-m", "yt_dlp", "--version"], capture_output=True, text=True)
    return result.stdout.strip() if result.returncode == 0 else None


def egress_ip():
    try:
        with urllib.request.urlopen("https://api.ipify.org", timeout=10) as response:
            return response.read().decode().strip()
    except OSError:
        return "unknown"


def render(results, version, ip):
    lines = [
        f"yt-dlp {version}, egress IP {ip}, machine {os.getenv('FLY_MACHINE_ID', 'unknown')}",
        "",
        "| Channel | Uploads feed | Livestreams feed | Video | Metadata | Original track | Download |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for r in results:
        lines.append(
            f"| {r.name} | {r.uploads_feed} | {r.livestreams_feed} | {r.video_id or '-'} | {r.metadata} "
            f"| {r.original_track} | {r.download} |"
        )
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--download", action="store_true", help="also download 60 s of audio per channel")
    args = parser.parse_args(argv)

    version = yt_dlp_version()
    if not version:
        print("yt-dlp is not installed: pip install 'yt-dlp[default]'", file=sys.stderr)
        return 2

    results = [probe_channel(channel_id, name, args.download) for channel_id, name in CHANNELS]
    print(render(results, version, egress_ip()))
    failed = [f"{r.name}: {', '.join(r.errors)}" for r in results if r.errors]
    if failed:
        print("\nFailed: " + "; ".join(failed))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
