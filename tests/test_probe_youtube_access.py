import json
import os
import subprocess
import sys
import urllib.error
from unittest.mock import MagicMock, patch

_REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_REPO_ROOT, "src", "scripts"))

import probe_youtube_access as probe  # noqa: E402

FEED = """<feed><entry><yt:videoId>abc123</yt:videoId></entry><entry><yt:videoId>def456</yt:videoId></entry></feed>"""

INFO = {
    "formats": [
        {"format_id": "251-0", "acodec": "opus", "vcodec": "none", "language": "en", "format_note": "English, medium"},
        {
            "format_id": "251-1",
            "acodec": "opus",
            "vcodec": "none",
            "language": "es-US",
            "format_note": "Spanish (US) original, medium",
        },
        {"format_id": "18", "acodec": "aac", "vcodec": "avc1"},
    ]
}


def feed_response(body=FEED, status=200):
    response = MagicMock()
    response.status = status
    response.read.return_value = body.encode()
    response.__enter__.return_value = response
    return response


def completed(returncode=0, stdout="", stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


def test_first_video_id_reads_the_first_entry():
    assert probe.first_video_id(FEED) == "abc123"
    assert probe.first_video_id("<feed></feed>") is None


def test_fetch_feed_counts_entries():
    with patch.object(probe.urllib.request, "urlopen", return_value=feed_response()) as urlopen:
        assert probe.fetch_feed("UCm8RLxPfpn7r6Nuu8lKnerQ", "UULF") == (200, 2, "abc123")
    assert "playlist_id=UULFm8RLxPfpn7r6Nuu8lKnerQ" in urlopen.call_args.args[0].full_url


def test_fetch_feed_reports_http_errors():
    error = urllib.error.HTTPError("url", 404, "Not Found", {}, None)
    with patch.object(probe.urllib.request, "urlopen", side_effect=error):
        assert probe.fetch_feed("UCx", "UULV") == (404, 0, None)


def test_original_track_prefers_the_original_note():
    assert probe.original_track(INFO) == "Spanish (US) original, medium"
    single = {"formats": [{"acodec": "opus", "vcodec": "none", "language": "es", "format_note": "medium"}]}
    assert probe.original_track(single) == "single track"


def test_describe_failure_names_the_bot_check():
    assert probe.describe_failure("ERROR: [youtube] x: Sign in to confirm you’re not a bot.") == "bot check"
    assert probe.describe_failure("WARNING: a\nERROR: Video unavailable\n") == "ERROR: Video unavailable"


def test_probe_channel_happy_path(tmp_path):
    def run(command, **kwargs):
        if "-J" in command:
            return completed(stdout=json.dumps(INFO))
        output = command[command.index("-o") + 1]
        with open(output.replace("%(ext)s", "webm"), "wb") as f:
            f.write(b"x" * 4096)
        return completed()

    with (
        patch.object(probe.urllib.request, "urlopen", side_effect=lambda *a, **k: feed_response()),
        patch.object(probe.subprocess, "run", side_effect=run) as run_mock,
    ):
        result = probe.probe_channel("UCm8RLxPfpn7r6Nuu8lKnerQ", "VOZ Media", download=True)

    assert result.errors == []
    assert result.uploads_feed == "200, 2 entries"
    assert result.metadata == "ok, 2 audio formats"
    assert result.download == "ok (4 KB for 60 s)"
    download_command = run_mock.call_args_list[1].args[0]
    assert probe.FEED_AUDIO_FORMAT in download_command
    assert "--download-sections" in download_command


def test_probe_channel_stops_at_a_bot_check():
    with (
        patch.object(probe.urllib.request, "urlopen", side_effect=lambda *a, **k: feed_response()),
        patch.object(probe.subprocess, "run", return_value=completed(1, stderr="Sign in to confirm you're not a bot")),
    ):
        result = probe.probe_channel("UCx", "X", download=True)
    assert result.metadata == "bot check"
    assert result.errors == ["metadata"]
    assert result.download == "skipped"


def test_probe_channel_without_videos():
    with patch.object(probe.urllib.request, "urlopen", side_effect=lambda *a, **k: feed_response("<feed/>")):
        result = probe.probe_channel("UCx", "X", download=False)
    assert result.errors == ["no video in uploads feed"]


def test_main_exits_2_without_yt_dlp(capsys):
    with patch.object(probe.subprocess, "run", return_value=completed(1)):
        assert probe.main([]) == 2


def test_main_renders_a_table_and_reports_failures(capsys):
    ok = probe.ChannelResult(name="A", uploads_feed="200, 15 entries", video_id="v1", metadata="ok")
    bad = probe.ChannelResult(name="B", errors=["metadata"])
    with (
        patch.object(probe, "yt_dlp_version", return_value="2026.12.06"),
        patch.object(probe, "egress_ip", return_value="203.0.113.7"),
        patch.object(probe, "probe_channel", side_effect=[ok, bad, ok]),
    ):
        assert probe.main(["--download"]) == 1
    out = capsys.readouterr().out
    assert "yt-dlp 2026.12.06, egress IP 203.0.113.7" in out
    assert "| A | 200, 15 entries |" in out
    assert "Failed: B: metadata" in out
