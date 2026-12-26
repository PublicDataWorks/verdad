import json
import os
import runpy
import subprocess
from datetime import datetime, timezone
from unittest.mock import MagicMock, Mock, patch

import pytest

from processing_pipeline.feed_downloader import feed_downloader
from processing_pipeline.feed_downloader import flows, tasks

SOURCE = {
    "id": "src-1",
    "type": "youtube",
    "external_id": "UCm8RLxPfpn7r6Nuu8lKnerQ",
    "display_name": "VOZ Media",
    "location_state": "Texas",
    "metadata": {},
}
PODCAST = {
    "id": "src-2",
    "type": "podcast",
    "external_id": "https://feeds.example.com/x.xml",
    "display_name": "La Hora",
    "location_state": None,
    "metadata": {"code": "LAHORA"},
}
ITEM = {
    "id": "11111111-2222-3333-4444-555555555555",
    "external_item_id": "vid1",
    "title": None,
    "item_url": "https://www.youtube.com/watch?v=vid1",
    "media_url": None,
    "published_at": "2026-12-10T10:00:00+00:00",
    "attempts": 1,
}
INFO = {"id": "vid1", "title": "Noticias", "duration": 2400, "live_status": "was_live", "release_timestamp": 1765360800}


def tone(path, seconds):
    subprocess.run(
        [
            "ffmpeg",
            "-nostdin",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=440:duration={seconds}",
        ]
        + ["-ac", "2", path],
        check=True,
    )
    return path


def completed(stdout="", returncode=0, stderr=""):
    return subprocess.CompletedProcess(args=[], returncode=returncode, stdout=stdout, stderr=stderr)


class TestHelpers:
    def test_source_code(self):
        assert tasks.source_code(SOURCE) == "VOZMEDIA"
        assert tasks.source_code(PODCAST) == "LAHORA"
        assert tasks.source_code({**PODCAST, "code": "HORA"}) == "HORA"
        assert tasks.source_code({**SOURCE, "display_name": "Univision 41 San Antonio"}) == "UNIVISION41SANANTON"[:18]
        assert tasks.source_code({**SOURCE, "display_name": "¡!"}) == "UCm8RLxPfpn7r6Nuu8"

    def test_caps(self):
        assert tasks.max_hours_per_day(SOURCE) == 4
        assert tasks.max_item_seconds(SOURCE) == 4 * 3600
        assert tasks.max_item_seconds({**SOURCE, "metadata": {"max_hours_per_day": 2, "max_item_hours": 6}}) == 6 * 3600

    @pytest.mark.parametrize("duration, count", [(60, 1), (1800, 1), (1860, 2), (5400, 3), (5401, 4)])
    def test_piece_count(self, duration, count):
        assert tasks.piece_count(duration) == count

    def test_start_time_prefers_the_livestream_start(self):
        assert tasks.start_time(ITEM, INFO) == datetime(2025, 12, 10, 10, 0, tzinfo=timezone.utc)
        assert tasks.start_time(ITEM, {"timestamp": None}) == datetime(2026, 12, 10, 10, 0, tzinfo=timezone.utc)
        assert tasks.start_time({**ITEM, "published_at": None}, None).tzinfo == timezone.utc

    def test_r2_key(self):
        assert tasks.r2_key(SOURCE, ITEM, tasks.Piece("p", 1800)) == f"feeds/youtube/VOZMEDIA/{ITEM['id']}_01800.mp3"

    def test_retry_fields_back_off_then_fail(self):
        first = tasks.retry_fields({"attempts": 1}, "boom")
        assert first["status"] == "new" and first["last_error"] == "boom"
        assert datetime.fromisoformat(first["next_attempt_at"]) > datetime.now(timezone.utc)
        assert tasks.retry_fields({"attempts": 3}, "boom") == {"status": "failed", "last_error": "boom"}

    def test_run_names_the_bot_check(self):
        with patch.object(
            tasks.subprocess,
            "run",
            return_value=completed(returncode=1, stderr="ERROR: Sign in to confirm you’re not a bot"),
        ):
            with pytest.raises(tasks.BotCheckError):
                tasks.run(["yt-dlp"], 10)
        with patch.object(tasks.subprocess, "run", return_value=completed(returncode=1, stderr="x\nERROR: gone\n")):
            with pytest.raises(RuntimeError, match="ERROR: gone"):
                tasks.run(["/usr/bin/ffmpeg"], 10)

    def test_run_keeps_the_error_line_not_the_hint_after_it(self):
        # yt-dlp's output for a region-blocked video, as seen from a cloud IP on Dec 12
        stderr = (
            "ERROR: [youtube] 3A2LicAgPFU: The uploader has not made this video available in your country\n"
            "This video is available in Puerto Rico, United States.\n"
            "You might want to use a VPN or a proxy server (with --proxy) to workaround.\n"
        )
        with patch.object(tasks.subprocess, "run", return_value=completed(returncode=1, stderr=stderr)):
            with pytest.raises(RuntimeError, match="not made this video available in your country"):
                tasks.run(["/usr/bin/python", "-m", "yt_dlp"], 10)


class TestResolveYoutube:
    def resolve(self, info, source=SOURCE, tmp_path=None):
        with patch.object(tasks.subprocess, "run", return_value=completed(json.dumps(info))) as run:
            result = tasks.resolve_youtube(ITEM, source, str(tmp_path))
        return result, run.call_args.args[0]

    def test_writes_info_json_for_the_download_step(self, tmp_path):
        (info, info_path), command = self.resolve(INFO, tmp_path=tmp_path)
        assert info["duration"] == 2400
        assert json.load(open(info_path))["id"] == "vid1"
        assert "--js-runtimes" in command and ITEM["item_url"] in command

    @pytest.mark.parametrize("status", ["is_live", "is_upcoming", "post_live"])
    def test_defers_livestreams_that_have_not_ended(self, status, tmp_path):
        with pytest.raises(tasks.DeferItem):
            self.resolve({**INFO, "live_status": status}, tmp_path=tmp_path)

    def test_skips_members_only(self, tmp_path):
        with pytest.raises(tasks.SkipItem, match="subscriber_only"):
            self.resolve({**INFO, "availability": "subscriber_only"}, tmp_path=tmp_path)

    def test_skips_items_longer_than_the_limit(self, tmp_path):
        with pytest.raises(tasks.SkipItem, match="5.0 h"):
            self.resolve({**INFO, "duration": 5 * 3600}, tmp_path=tmp_path)

    def test_download_picks_the_original_track(self, tmp_path):
        def run(command, **kwargs):
            (tmp_path / "source.webm").write_bytes(b"audio")
            (tmp_path / "source.webm.part").write_bytes(b"")
            return completed()

        with patch.object(tasks.subprocess, "run", side_effect=run) as run_mock:
            path = tasks.download_youtube(str(tmp_path / "info.json"), str(tmp_path))
        assert path == str(tmp_path / "source.webm")
        command = run_mock.call_args.args[0]
        assert command[command.index("-f") + 1] == "bestaudio[format_note*=original]/bestaudio"
        assert "--load-info-json" in command

    def test_download_without_a_file_fails(self, tmp_path):
        with patch.object(tasks.subprocess, "run", return_value=completed()):
            with pytest.raises(RuntimeError, match="no audio file"):
                tasks.download_youtube("info.json", str(tmp_path))


def test_download_podcast_streams_to_disk(tmp_path):
    response = MagicMock()
    response.__enter__.return_value = response
    response.iter_content.return_value = [b"ab", b"cd"]
    with patch.object(tasks.requests, "get", return_value=response) as get:
        path = tasks.download_podcast("https://cdn.example.com/e.mp3", str(tmp_path))
    assert open(path, "rb").read() == b"abcd"
    assert get.call_args.kwargs["stream"] is True


def test_split_into_equal_pieces_with_real_ffmpeg(tmp_path):
    source = tone(str(tmp_path / "in.wav"), 5)
    duration = tasks.probe_duration(source)
    assert duration == pytest.approx(5, abs=0.1)

    pieces = tasks.split_into_pieces(source, duration, str(tmp_path), stem="item", max_seconds=2)

    assert [p.offset_seconds for p in pieces] == [0, 2, 3]  # three equal pieces of ~1.67 s
    for piece in pieces:
        assert os.path.exists(piece.path) and piece.path.endswith(".mp3")
        probe = subprocess.run(
            ["ffprobe", "-v", "error", "-show_entries", "stream=channels", "-of", "csv=p=0", piece.path],
            capture_output=True,
            text=True,
        )
        assert probe.stdout.strip() == "1"


def test_audio_shorter_than_a_piece_stays_one_piece_with_real_ffmpeg(tmp_path):
    # With no cut points ffmpeg's segment muxer falls back to its 2-second default; found in the end-to-end check
    source = tone(str(tmp_path / "in.wav"), 5)
    duration = tasks.probe_duration(source)

    pieces = tasks.split_into_pieces(source, duration, str(tmp_path), stem="item", max_seconds=10)

    assert [p.offset_seconds for p in pieces] == [0]
    assert tasks.probe_duration(pieces[0].path) == pytest.approx(5, abs=0.2)


def test_store_pieces_skips_pieces_inserted_by_an_earlier_attempt(tmp_path):
    first, second = tmp_path / "a.mp3", tmp_path / "b.mp3"
    first.write_bytes(b"1")
    second.write_bytes(b"22")
    client = MagicMock()
    client.get_audio_files_for_feed_item.return_value = [{"id": "af-0", "source_offset_seconds": 0}]
    client.insert_audio_file.return_value = {"id": "af-1"}
    s3 = MagicMock()
    started = datetime(2026, 12, 10, 23, 45, 0, 500, tzinfo=timezone.utc)

    ids = tasks.store_pieces(
        client, s3, "bucket", SOURCE, ITEM, [tasks.Piece(str(first), 0), tasks.Piece(str(second), 1800)], started
    )

    assert ids == ["af-0", "af-1"]
    s3.upload_file.assert_called_once_with(str(second), "bucket", f"feeds/youtube/VOZMEDIA/{ITEM['id']}_01800.mp3")
    kwargs = client.insert_audio_file.call_args.kwargs
    assert kwargs["recorded_at"] == "2026-12-11T00:15:00+00:00"
    assert kwargs["recording_day_of_week"] == "Friday"
    assert kwargs["radio_station_name"] == "VOZ Media"
    assert kwargs["radio_station_code"] == "VOZMEDIA"
    assert kwargs["location_state"] == "Texas"
    assert kwargs["file_size"] == 2
    assert (kwargs["source_id"], kwargs["feed_item_id"], kwargs["source_offset_seconds"]) == ("src-1", ITEM["id"], 1800)


class TestProcessFeedItem:
    def run_process(self, claimed, tmp_path, **patches):
        client = MagicMock()
        defaults = {
            "resolve_youtube": Mock(return_value=(INFO, "info.json")),
            "download_youtube": Mock(return_value="source.webm"),
            "download_podcast": Mock(return_value=str(tmp_path / "ep.mp3")),
            "probe_duration": Mock(return_value=2400.4),
            "split_into_pieces": Mock(return_value=[tasks.Piece("a", 0), tasks.Piece("b", 1200)]),
            "store_pieces": Mock(return_value=["af-0", "af-1"]),
        } | patches
        with patch.multiple(tasks, **defaults):
            outcome = tasks.process_feed_item(client, MagicMock(), "bucket", claimed, str(tmp_path))
        return outcome, client.update_feed_item.call_args.args[1], defaults

    def test_youtube_success(self, tmp_path):
        outcome, fields, mocks = self.run_process({"item": ITEM, "source": SOURCE}, tmp_path)
        assert outcome == "downloaded"
        assert fields["status"] == "downloaded" and fields["audio_file_id"] == "af-0"
        assert fields["duration_seconds"] == 2400 and fields["title"] == "Noticias"
        assert fields["last_error"] is None and fields["next_attempt_at"] is None
        assert mocks["store_pieces"].call_args.args[-1] == datetime(2025, 12, 10, 10, 0, tzinfo=timezone.utc)
        mocks["download_podcast"].assert_not_called()

    def test_podcast_downloads_the_enclosure(self, tmp_path):
        (tmp_path / "ep.mp3").write_bytes(b"x")
        item = {**ITEM, "title": "Ep", "media_url": "https://cdn.example.com/ep.mp3"}
        outcome, fields, mocks = self.run_process({"item": item, "source": PODCAST}, tmp_path)
        assert outcome == "downloaded" and "title" not in fields
        mocks["download_podcast"].assert_called_once_with("https://cdn.example.com/ep.mp3", str(tmp_path))
        mocks["resolve_youtube"].assert_not_called()

    def test_empty_podcast_file_is_a_failure(self, tmp_path):
        (tmp_path / "ep.mp3").write_bytes(b"")
        outcome, fields, _ = self.run_process({"item": ITEM, "source": PODCAST}, tmp_path)
        assert outcome == "failed" and "empty audio file" in fields["last_error"]

    def test_deferred_livestream_gives_the_attempt_back(self, tmp_path):
        resolve = Mock(side_effect=tasks.DeferItem("livestream not ready (is_live)"))
        outcome, fields, _ = self.run_process({"item": ITEM, "source": SOURCE}, tmp_path, resolve_youtube=resolve)
        assert outcome == "deferred"
        assert fields["status"] == "new" and fields["attempts"] == 0
        assert datetime.fromisoformat(fields["next_attempt_at"]) > datetime.now(timezone.utc)

    def test_too_long_after_download_is_skipped(self, tmp_path):
        (tmp_path / "ep.mp3").write_bytes(b"x")
        outcome, fields, _ = self.run_process(
            {"item": ITEM, "source": PODCAST}, tmp_path, probe_duration=Mock(return_value=5 * 3600)
        )
        assert outcome == "skipped" and fields["status"] == "skipped"

    def test_failure_is_retried_then_failed(self, tmp_path):
        download = Mock(side_effect=RuntimeError("HTTP 403"))
        outcome, fields, _ = self.run_process({"item": ITEM, "source": SOURCE}, tmp_path, download_youtube=download)
        assert outcome == "failed" and fields["status"] == "new" and "HTTP 403" in fields["last_error"]

        outcome, fields, _ = self.run_process(
            {"item": {**ITEM, "attempts": 3}, "source": SOURCE}, tmp_path, download_youtube=download
        )
        assert fields["status"] == "failed"

    def test_bot_check_outcome(self, tmp_path):
        resolve = Mock(side_effect=tasks.BotCheckError("YouTube bot check: sign in"))
        outcome, fields, _ = self.run_process({"item": ITEM, "source": SOURCE}, tmp_path, resolve_youtube=resolve)
        assert outcome == "bot_check" and fields["status"] == "new"

    def test_status_write_failure_is_logged_not_raised(self, tmp_path):
        client = MagicMock()
        client.update_feed_item.side_effect = RuntimeError("db down")
        with patch.multiple(tasks, resolve_youtube=Mock(side_effect=tasks.SkipItem("x"))):
            assert (
                tasks.process_feed_item(client, MagicMock(), "b", {"item": ITEM, "source": SOURCE}, str(tmp_path))
                == "skipped"
            )


class TestFlow:
    @pytest.fixture
    def client(self):
        client = MagicMock()
        client.sweep_stuck_feed_items.return_value = {"requeued": 1, "failed": 0}
        with patch.object(flows, "SupabaseClient", return_value=client), patch.object(flows, "boto3"):
            yield client

    def test_processes_one_item_without_repeat(self, client):
        client.get_a_new_feed_item_and_reserve_it.return_value = {"item": ITEM, "source": SOURCE}
        with (
            patch.object(flows, "process_feed_item", return_value="downloaded") as process,
            patch.object(flows.time, "sleep") as sleep,
        ):
            feed_downloader(repeat=False)
        process.assert_called_once()
        client.sweep_stuck_feed_items.assert_called_once()
        sleep.assert_not_called()

    def test_sleep_times(self, client):
        client.get_a_new_feed_item_and_reserve_it.side_effect = [{"item": ITEM, "source": SOURCE}] * 2 + [None]
        client.get_feed_sources_at_daily_cap.return_value = []
        with (
            patch.object(flows, "process_feed_item", side_effect=["bot_check", "downloaded"]),
            patch.object(flows.time, "sleep", side_effect=[None, None, StopIteration]) as sleep,
        ):
            with pytest.raises(StopIteration):
                feed_downloader(repeat=True)
        assert [c.args[0] for c in sleep.call_args_list] == [600, 2, 60]

    def test_logs_sources_at_cap_only_when_the_list_changes(self, capsys):
        client = MagicMock()
        at_cap = [{"display_name": "VOZ Media", "downloaded_seconds": 14400, "max_hours_per_day": 4}]
        client.get_feed_sources_at_daily_cap.side_effect = [at_cap, at_cap, [], RuntimeError("x")]
        state = flows.log_sources_at_cap(client, None)
        state = flows.log_sources_at_cap(client, state)
        state = flows.log_sources_at_cap(client, state)
        assert flows.log_sources_at_cap(client, state) == ()
        out = capsys.readouterr().out
        assert out.count("Daily cap reached for VOZ Media: 4.0 h of 4 h") == 1
        assert "No source is at its daily cap" in out

    def test_sweep_errors_are_printed(self, capsys):
        client = MagicMock()
        client.sweep_stuck_feed_items.side_effect = RuntimeError("down")
        flows.sweep_stuck_items(client)
        assert "sweep_stuck_feed_items failed" in capsys.readouterr().out


def test_main_serves_the_feed_downloader(monkeypatch):
    monkeypatch.setenv("FLY_PROCESS_GROUP", "feed_downloader")
    with (
        patch.dict("sys.modules", {"sentry_sdk": Mock()}),
        patch("prefect.serve") as serve,
        patch.object(feed_downloader, "to_deployment", create=True) as to_deployment,
    ):
        runpy.run_module("processing_pipeline.main", run_name="__main__")
    assert to_deployment.call_args.kwargs["name"] == "Feed Downloader"
    serve.assert_called_once_with(to_deployment.return_value, limit=2)
