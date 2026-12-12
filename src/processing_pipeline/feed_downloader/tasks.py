"""Turn one claimed feed item into 30-minute audio_files rows (VER-522).

YouTube: yt-dlp resolves the video, picks the original-language track (VOZ videos carry auto-dubs, and YouTube
marks the English dub as default; VER-331), and downloads it. Podcasts: the RSS enclosure (`media_url`) is fetched
directly. Both go through ffmpeg to 64 kbps mono MP3, cut into equal pieces of 30 minutes or less, uploaded to R2,
and inserted as ordinary audio_files rows, so Stage 1 onwards needs no change.
"""

import json
import math
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import requests

from utils import optional_task

PIECE_MAX_SECONDS = 1800  # Stage 1 is tuned for the radio recorders' 30-minute files
AUDIO_BITRATE = "64k"
AUDIO_CHANNELS = 1
DEFAULT_MAX_HOURS_PER_DAY = 4  # same default as fetch_a_new_feed_item_and_reserve_it
MAX_ATTEMPTS = 3
RETRY_BASE_MINUTES = 15
LIVE_RETRY_MINUTES = 60
YT_DLP_TIMEOUT_SECONDS = 2 * 3600
# Original-language track first; single-track videos have no "original" note and take plain bestaudio
YOUTUBE_AUDIO_FORMAT = "bestaudio[format_note*=original]/bestaudio"
BOT_CHECK_TEXT = "confirm you"  # "Sign in to confirm you're not a bot"
NOT_ENDED_LIVE_STATUSES = {"is_live", "is_upcoming", "post_live"}


class DeferItem(Exception):
    """Not ready yet (a livestream still running or still processing): try again later without using an attempt."""


class SkipItem(Exception):
    """Will never be downloaded (too long, members only): mark skipped."""


class BotCheckError(RuntimeError):
    """YouTube asked to sign in. Every download from this IP will fail the same way for a while."""


@dataclass
class Piece:
    path: str
    offset_seconds: int


def max_hours_per_day(source):
    return float((source.get("metadata") or {}).get("max_hours_per_day", DEFAULT_MAX_HOURS_PER_DAY))


def max_item_seconds(source):
    # One item longer than the whole daily cap would blow through it; skip it unless PDW raises max_item_hours
    metadata = source.get("metadata") or {}
    return float(metadata.get("max_item_hours", max_hours_per_day(source))) * 3600


def source_code(source):
    """Readable code for audio_files.radio_station_code until sources gets a code column (VER-528).

    Radio codes look like "KABA - 90.3 FM"; for feeds we use sources.code (VER-528, same rule as below), else
    metadata.code, else the display name in capitals without spaces ("VOZMEDIA").
    """
    code = source.get("code") or (source.get("metadata") or {}).get("code")
    if code:
        return code
    return re.sub(r"[^A-Z0-9]", "", source["display_name"].upper())[:18] or source["external_id"][:18]


def run(command, timeout):
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    if result.returncode != 0:
        stderr = result.stderr or ""
        if BOT_CHECK_TEXT in stderr:
            raise BotCheckError("YouTube bot check: " + error_line(stderr))
        raise RuntimeError(f"{os.path.basename(command[0])} failed: {error_line(stderr)}")
    return result.stdout


def error_line(text):
    """The line that says what went wrong: yt-dlp's last "ERROR:" line, else the last line.

    yt-dlp can follow its ERROR with hints ("You might want to use a VPN or a proxy server..."), which on their own
    do not tell an admin that the video is region-blocked.
    """
    lines = [line for line in (text or "").strip().splitlines() if line.strip()]
    errors = [line for line in lines if line.lstrip().startswith("ERROR:")]
    return (errors or lines or ["no output"])[-1][:500]


def yt_dlp_base():
    # node is in the processing-worker image; yt-dlp needs a JS runtime for YouTube's challenges
    return [sys.executable, "-m", "yt_dlp", "--js-runtimes", "node", "--no-playlist", "--quiet", "--no-warnings"]


def resolve_youtube(item, source, workdir):
    """yt-dlp metadata for the video, written to an info.json the download step reuses (one player request)."""
    stdout = run(yt_dlp_base() + ["-J", "--skip-download", item["item_url"]], YT_DLP_TIMEOUT_SECONDS)
    info = json.loads(stdout)
    live_status = info.get("live_status")
    if live_status in NOT_ENDED_LIVE_STATUSES:
        raise DeferItem(f"livestream not ready ({live_status})")
    if info.get("availability") in {"subscriber_only", "premium_only", "needs_auth"}:
        raise SkipItem(f"not public ({info['availability']})")
    duration = info.get("duration")
    if duration and duration > max_item_seconds(source):
        raise SkipItem(f"{duration / 3600:.1f} h is longer than the {max_item_seconds(source) / 3600:g} h item limit")
    info_path = os.path.join(workdir, "info.json")
    with open(info_path, "w") as f:
        f.write(stdout)
    return info, info_path


def download_youtube(info_path, workdir):
    output = os.path.join(workdir, "source.%(ext)s")
    run(
        yt_dlp_base() + ["--load-info-json", info_path, "-f", YOUTUBE_AUDIO_FORMAT, "-o", output],
        YT_DLP_TIMEOUT_SECONDS,
    )
    return find_source_file(workdir)


def download_podcast(media_url, workdir):
    path = os.path.join(workdir, "source.audio")
    with requests.get(media_url, stream=True, timeout=60, headers={"User-Agent": "verdad-feed-downloader/1.0"}) as r:
        r.raise_for_status()
        with open(path, "wb") as f:
            for chunk in r.iter_content(chunk_size=1 << 20):
                f.write(chunk)
    return path


def find_source_file(workdir):
    for name in sorted(os.listdir(workdir)):
        if name.startswith("source.") and not name.endswith((".json", ".part")):
            return os.path.join(workdir, name)
    raise RuntimeError("yt-dlp wrote no audio file")


def probe_duration(path):
    stdout = run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "default=nw=1:nk=1", path], 300)
    return float(stdout.strip())


def piece_count(duration_seconds, max_seconds=PIECE_MAX_SECONDS):
    # Equal pieces, so a 31-minute video becomes two 15.5-minute pieces rather than 30 min + a 1-minute tail
    return max(1, math.ceil(duration_seconds / max_seconds))


def split_into_pieces(path, duration_seconds, workdir, stem, max_seconds=PIECE_MAX_SECONDS):
    """Transcode to 64 kbps mono MP3 and cut into equal pieces of max_seconds or less."""
    count = piece_count(duration_seconds, max_seconds)
    # Explicit cut points, not -segment_time: frame rounding would otherwise leave a sub-second last piece
    cuts = [f"{duration_seconds * k / count:.3f}" for k in range(1, count)]
    pattern = os.path.join(workdir, f"{stem}_%03d.mp3")
    segment_list = os.path.join(workdir, "pieces.csv")
    command = ["ffmpeg", "-nostdin", "-hide_banner", "-loglevel", "error", "-y", "-i", path, "-vn"]
    command += ["-ac", str(AUDIO_CHANNELS), "-b:a", AUDIO_BITRATE, "-acodec", "libmp3lame"]
    command += ["-f", "segment", "-reset_timestamps", "1"]
    if cuts:
        command += ["-segment_times", ",".join(cuts)]
    else:
        # One piece: without cut points the segment muxer would cut every 2 seconds (its -segment_time default)
        command += ["-segment_time", str(math.ceil(duration_seconds) + 60)]
    command += ["-segment_list", segment_list, "-segment_list_type", "csv", pattern]
    run(command, 3600)

    pieces = []
    with open(segment_list) as f:
        for line in f:
            name, start, _end = line.strip().rsplit(",", 2)
            pieces.append(Piece(path=os.path.join(workdir, name), offset_seconds=int(round(float(start)))))
    if not pieces:
        raise RuntimeError("ffmpeg wrote no pieces")
    return pieces


def start_time(item, info):
    """When the audio starts: the livestream start or upload time from yt-dlp, else the feed's published_at."""
    for key in ("release_timestamp", "timestamp"):
        if info and info.get(key):
            return datetime.fromtimestamp(info[key], tz=timezone.utc)
    if item.get("published_at"):
        return datetime.fromisoformat(item["published_at"]).astimezone(timezone.utc)
    return datetime.now(timezone.utc)


def r2_key(source, item, piece):
    return f"feeds/{source['type']}/{source_code(source)}/{item['id']}_{piece.offset_seconds:05d}.mp3"


@optional_task(log_prints=True)
def store_pieces(supabase_client, s3_client, bucket, source, item, pieces, started_at):
    """Upload and insert each piece; pieces inserted by an earlier attempt are kept, not duplicated."""
    existing = supabase_client.get_audio_files_for_feed_item(item["id"])
    by_offset = {row["source_offset_seconds"]: row["id"] for row in existing}
    ids = []
    for piece in pieces:
        if piece.offset_seconds in by_offset:
            ids.append(by_offset[piece.offset_seconds])
            continue
        key = r2_key(source, item, piece)
        s3_client.upload_file(piece.path, bucket, key)
        recorded_at = (started_at + timedelta(seconds=piece.offset_seconds)).replace(microsecond=0)
        row = supabase_client.insert_audio_file(
            radio_station_name=source["display_name"],
            radio_station_code=source_code(source),
            location_state=source.get("location_state"),
            recorded_at=recorded_at.isoformat(),
            recording_day_of_week=recorded_at.strftime("%A"),
            file_path=key,
            file_size=os.path.getsize(piece.path),
            source_id=source["id"],
            feed_item_id=item["id"],
            source_offset_seconds=piece.offset_seconds,
        )
        ids.append(row["id"])
    return ids


def retry_fields(item, error):
    attempts = item.get("attempts") or 1  # the claim already counted this attempt
    if attempts >= MAX_ATTEMPTS:
        return {"status": "failed", "last_error": error}
    delay = timedelta(minutes=RETRY_BASE_MINUTES * 2 ** (attempts - 1))
    return {
        "status": "new",
        "last_error": error,
        "next_attempt_at": (datetime.now(timezone.utc) + delay).isoformat(),
    }


@optional_task(log_prints=True)
def process_feed_item(supabase_client, s3_client, bucket, claimed, workdir):
    """Download, split, upload and insert one item, then write its final status. Returns the outcome name."""
    item, source = claimed["item"], claimed["source"]
    label = f"{source['display_name']} / {item.get('title') or item['external_item_id']}"
    try:
        info = None
        if source["type"] == "youtube":
            info, info_path = resolve_youtube(item, source, workdir)
            path = download_youtube(info_path, workdir)
        else:
            path = download_podcast(item.get("media_url") or item["item_url"], workdir)
            if os.path.getsize(path) == 0:
                raise RuntimeError("empty audio file")

        duration = probe_duration(path)
        if duration > max_item_seconds(source):
            raise SkipItem(
                f"{duration / 3600:.1f} h is longer than the {max_item_seconds(source) / 3600:g} h item limit"
            )
        pieces = split_into_pieces(path, duration, workdir, stem=item["id"])
        ids = store_pieces(supabase_client, s3_client, bucket, source, item, pieces, start_time(item, info))
        fields = {
            "status": "downloaded",
            "audio_file_id": ids[0],
            "duration_seconds": int(round(duration)),
            "downloaded_at": datetime.now(timezone.utc).isoformat(),
            "last_error": None,
            "next_attempt_at": None,
        }
        if not item.get("title") and info and info.get("title"):
            fields["title"] = info["title"]
        outcome = "downloaded"
        print(f"{label}: {duration / 60:.0f} min in {len(pieces)} piece(s)")
    except DeferItem as e:
        fields = {
            "status": "new",
            "attempts": max((item.get("attempts") or 1) - 1, 0),
            "last_error": str(e),
            "next_attempt_at": (datetime.now(timezone.utc) + timedelta(minutes=LIVE_RETRY_MINUTES)).isoformat(),
        }
        outcome = "deferred"
        print(f"{label}: deferred, {e}")
    except SkipItem as e:
        fields = {"status": "skipped", "last_error": str(e)}
        outcome = "skipped"
        print(f"{label}: skipped, {e}")
    except Exception as e:
        fields = retry_fields(item, f"{type(e).__name__}: {e}"[:2000])
        outcome = "bot_check" if isinstance(e, BotCheckError) else "failed"
        print(f"{label}: {fields['status']} after attempt {item.get('attempts')}: {fields['last_error']}")

    try:
        supabase_client.update_feed_item(item["id"], fields)
    except Exception as e:
        # The stuck sweep requeues it after 2 hours
        print(f"{label}: failed to write status {fields['status']}: {e}")
    return outcome
