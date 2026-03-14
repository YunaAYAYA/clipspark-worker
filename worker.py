"""
ClipSpark Video Processing Worker
Runs on Railway with FFmpeg + yt-dlp.

Environment variables required:
  SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY, WORKER_SECRET
"""

import os, json, subprocess, tempfile, uuid, logging, textwrap
from http.server import HTTPServer, BaseHTTPRequestHandler
from supabase import create_client

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("worker")

SUPABASE_URL = os.environ["SUPABASE_URL"]
SUPABASE_KEY = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
WORKER_SECRET = os.environ.get("WORKER_SECRET", "changeme")

sb = create_client(SUPABASE_URL, SUPABASE_KEY)


def download_youtube(url: str, out_dir: str) -> str:
    """Download YouTube video using yt-dlp, return file path."""
    out_template = os.path.join(out_dir, "source.%(ext)s")
    cmd = [
        "yt-dlp",
        "-f", "bestvideo[height<=1080]+bestaudio/best[height<=1080]",
        "--merge-output-format", "mp4",
        "-o", out_template,
        "--no-playlist",
        url,
    ]
    log.info("Downloading: %s", " ".join(cmd))
    subprocess.run(cmd, check=True, capture_output=True, text=True)
    # Find the downloaded file
    for f in os.listdir(out_dir):
        if f.startswith("source"):
            return os.path.join(out_dir, f)
    raise FileNotFoundError("yt-dlp produced no output file")


def download_from_storage(storage_path: str, out_dir: str) -> str:
    """Download uploaded video from Supabase storage."""
    res = sb.storage.from_("videos").create_signed_url(storage_path, 3600)
    signed_url = res.get("signedURL") or res.get("signedUrl")
    if not signed_url:
        raise ValueError(f"Could not get signed URL for {storage_path}")
    out_path = os.path.join(out_dir, "source.mp4")
    subprocess.run(["curl", "-sL", "-o", out_path, signed_url], check=True)
    return out_path


def cut_clip_vertical(source: str, start: float, end: float, srt_content: str | None, out_path: str):
    """
    Cut a clip from source video, convert to 9:16 vertical,
    optionally burn SRT captions.
    """
    duration = end - start
    # Build filter: crop to center 9:16, then scale to 1080x1920
    vf_parts = [
        "crop=ih*9/16:ih",
        "scale=1080:1920",
    ]

    cmd = [
        "ffmpeg", "-y",
        "-ss", str(start),
        "-i", source,
        "-t", str(duration),
    ]

    # If SRT provided, write temp file and burn subtitles
    srt_path = None
    if srt_content and srt_content.strip():
        srt_path = out_path.replace(".mp4", ".srt")
        with open(srt_path, "w") as f:
            f.write(srt_content)
        vf_parts.append(
            f"subtitles={srt_path}:force_style='FontSize=22,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,Outline=2,Alignment=2,MarginV=60'"
        )

    cmd += [
        "-vf", ",".join(vf_parts),
        "-c:v", "libx264", "-preset", "fast", "-crf", "23",
        "-c:a", "aac", "-b:a", "128k",
        "-movflags", "+faststart",
        out_path,
    ]

    log.info("FFmpeg: %s", " ".join(cmd))
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        log.error("FFmpeg stderr: %s", result.stderr[-500:])
        raise RuntimeError(f"FFmpeg failed: {result.stderr[-200:]}")

    if srt_path and os.path.exists(srt_path):
        os.remove(srt_path)


def upload_clip(local_path: str, video_id: str, clip_id: str) -> str:
    """Upload processed clip to Supabase storage 'clips' bucket."""
    storage_path = f"{video_id}/{clip_id}.mp4"
    with open(local_path, "rb") as f:
        sb.storage.from_("clips").upload(storage_path, f, {"content-type": "video/mp4"})
    # Get public URL
    public_url = sb.storage.from_("clips").get_public_url(storage_path)
    return public_url


def process_video(video_id: str):
    """Main processing pipeline for a single video."""
    log.info("Processing video %s", video_id)

    # Fetch video record
    video = sb.table("videos").select("*").eq("id", video_id).single().execute().data
    if not video:
        raise ValueError(f"Video {video_id} not found")

    sb.table("videos").update({"status": "rendering"}).eq("id", video_id).execute()

    with tempfile.TemporaryDirectory() as tmp:
        # Step 1: Download source video
        if video["source_type"] == "youtube":
            source_path = download_youtube(video["source_url"], tmp)
        else:
            source_path = download_from_storage(video["storage_path"], tmp)

        # Step 2: Fetch clips for this video
        clips = sb.table("clips").select("*").eq("video_id", video_id).order("start_time").execute().data
        if not clips:
            log.warning("No clips found for video %s", video_id)
            sb.table("videos").update({"status": "ready"}).eq("id", video_id).execute()
            return {"clips_processed": 0}

        results = []
        for clip in clips:
            clip_out = os.path.join(tmp, f"{clip['id']}.mp4")

            # Step 3: Cut + convert to vertical + burn captions
            cut_clip_vertical(
                source=source_path,
                start=float(clip["start_time"]),
                end=float(clip["end_time"]),
                srt_content=clip.get("srt_content"),
                out_path=clip_out,
            )

            # Step 4: Upload to Supabase storage
            public_url = upload_clip(clip_out, video_id, clip["id"])
            storage_path = f"{video_id}/{clip['id']}.mp4"

            # Step 5: Update clip record with storage path
            sb.table("clips").update({"storage_path": storage_path}).eq("id", clip["id"]).execute()

            results.append({"clip_id": clip["id"], "url": public_url})
            log.info("Clip %s processed and uploaded", clip["id"])

        # Mark video as ready
        sb.table("videos").update({"status": "ready"}).eq("id", video_id).execute()
        log.info("Video %s complete: %d clips", video_id, len(results))
        return {"clips_processed": len(results), "clips": results}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        if self.path == "/health":
            self._respond(200, {"status": "ok"})
            return

        # Auth check
        auth = self.headers.get("Authorization", "")
        if auth != f"Bearer {WORKER_SECRET}":
            self._respond(401, {"error": "unauthorized"})
            return

        content_length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(content_length)) if content_length else {}

        if self.path == "/process":
            video_id = body.get("video_id")
            if not video_id:
                self._respond(400, {"error": "video_id required"})
                return
            try:
                result = process_video(video_id)
                self._respond(200, result)
            except Exception as e:
                log.exception("Processing error")
                # Mark as failed
                try:
                    sb.table("videos").update({
                        "status": "failed",
                        "error_message": str(e)[:500]
                    }).eq("id", video_id).execute()
                except:
                    pass
                self._respond(500, {"error": str(e)})
        else:
            self._respond(404, {"error": "not found"})

    def do_GET(self):
        if self.path == "/health":
            self._respond(200, {"status": "ok"})
        else:
            self._respond(404, {"error": "not found"})

    def _respond(self, code, data):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def log_message(self, fmt, *args):
        log.info(fmt, *args)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(("0.0.0.0", port), Handler)
    log.info("Worker listening on port %d", port)
    server.serve_forever()
