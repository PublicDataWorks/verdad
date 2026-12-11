"""Local stand-in for YouTube and podcast hosts, for the feed ingestion end-to-end check.

Serves a YouTube-format Atom feed, a podcast RSS feed (with ETag / Last-Modified so the poller's 304 path runs),
and the audio files the feeds point at. Audio is generated with ffmpeg on first start.

    python scripts/e2e_feeds/feed_server.py --dir /var/tmp/verdad-e2e/www --port 8765
"""

import argparse
import hashlib
import http.server
import os
import subprocess
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

BASE = "http://127.0.0.1:{port}"

# name -> seconds of audio
MEDIA = {
    "yt_recent.mp3": 10 * 60,  # one piece
    "pod_long.mp3": 65 * 60,  # three equal pieces of 21:40
    "pod_short.mp3": 5 * 60,  # held back by the daily cap after pod_long
    "pod_old.mp3": 60,  # published 30 days ago: skipped by the poller, picked up by the backfill
}


def make_media(directory):
    os.makedirs(os.path.join(directory, "media"), exist_ok=True)
    for name, seconds in MEDIA.items():
        path = os.path.join(directory, "media", name)
        if os.path.exists(path):
            continue
        # A tone that changes pitch every second: real audio frames, cheap to make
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
                f"aevalsrc=0.2*sin(2*PI*(300+100*mod(floor(t)\\,5))*t):s=22050:d={seconds}",
                "-ac",
                "2",
                "-b:a",
                "96k",
                path,
            ],
            check=True,
        )


def feeds(port, now):
    base = BASE.format(port=port)

    def rfc822(dt):
        return format_datetime(dt)

    def iso(dt):
        return dt.strftime("%Y-%m-%dT%H:%M:%S+00:00")

    youtube = f"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns:yt="http://www.youtube.com/xml/schemas/2015" xmlns:media="http://search.yahoo.com/mrss/"
      xmlns="http://www.w3.org/2005/Atom">
  <title>E2E Test Channel</title>
  <entry>
    <id>yt:video:E2Erecent01</id>
    <yt:videoId>E2Erecent01</yt:videoId>
    <yt:channelId>UCe2etestchannel000000000</yt:channelId>
    <title>Noticiero de prueba (reciente)</title>
    <link rel="alternate" href="{base}/media/yt_recent.mp3"/>
    <published>{iso(now - timedelta(hours=3))}</published>
  </entry>
  <entry>
    <id>yt:video:E2Eold00001</id>
    <yt:videoId>E2Eold00001</yt:videoId>
    <title>Video viejo</title>
    <link rel="alternate" href="{base}/media/yt_recent.mp3"/>
    <published>{iso(now - timedelta(days=40))}</published>
  </entry>
</feed>
"""
    podcast = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
<channel>
  <title>E2E Test Podcast</title>
  <item>
    <guid>e2e-pod-long</guid><title>Episodio largo</title>
    <link>{base}/episodes/long</link>
    <pubDate>{rfc822(now - timedelta(hours=5))}</pubDate>
    <itunes:duration>1:05:00</itunes:duration>
    <enclosure url="{base}/media/pod_long.mp3" type="audio/mpeg" length="0"/>
  </item>
  <item>
    <guid>e2e-pod-short</guid><title>Episodio corto</title>
    <link>{base}/episodes/short</link>
    <pubDate>{rfc822(now - timedelta(hours=2))}</pubDate>
    <itunes:duration>300</itunes:duration>
    <enclosure url="{base}/media/pod_short.mp3" type="audio/mpeg" length="0"/>
  </item>
  <item>
    <guid>e2e-pod-missing</guid><title>Episodio con enlace roto</title>
    <pubDate>{rfc822(now - timedelta(hours=1))}</pubDate>
    <enclosure url="{base}/media/does_not_exist.mp3" type="audio/mpeg" length="0"/>
  </item>
  <item>
    <guid>e2e-pod-text-only</guid><title>Nota sin audio</title>
    <pubDate>{rfc822(now - timedelta(hours=1))}</pubDate>
  </item>
  <item>
    <guid>e2e-pod-old</guid><title>Episodio de hace un mes</title>
    <pubDate>{rfc822(now - timedelta(days=30))}</pubDate>
    <itunes:duration>60</itunes:duration>
    <enclosure url="{base}/media/pod_old.mp3" type="audio/mpeg" length="0"/>
  </item>
</channel>
</rss>
"""
    return {"/youtube.xml": youtube.encode(), "/podcast.xml": podcast.encode()}


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dir", required=True)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    make_media(args.dir)
    started = datetime.now(timezone.utc).replace(microsecond=0)
    documents = feeds(args.port, started)
    last_modified = format_datetime(started, usegmt=True)
    log_path = os.path.join(args.dir, "requests.log")

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=args.dir, **kw)

        def do_GET(self):
            if self.path in documents:
                body = documents[self.path]
                etag = '"' + hashlib.sha1(body).hexdigest()[:16] + '"'
                if self.headers.get("If-None-Match") == etag:
                    self.send_response(304)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/xml")
                self.send_header("ETag", etag)
                self.send_header("Last-Modified", last_modified)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            super().do_GET()

        def log_message(self, fmt, *a):
            with open(log_path, "a") as f:
                f.write(f"{datetime.now(timezone.utc).isoformat()} {self.headers.get('User-Agent')} {fmt % a}\n")

    http.server.ThreadingHTTPServer(("127.0.0.1", args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
