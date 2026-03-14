# ClipSpark Video Processing Worker

A Docker-based worker service that runs on Railway to process video clips using FFmpeg and yt-dlp.

## What it does

1. **Downloads** YouTube videos (via yt-dlp) or uploaded files (from Supabase Storage)
2. **Cuts** clips using start/end timestamps from the database
3. **Converts** clips to vertical 9:16 format (1080×1920)
4. **Burns captions** using SRT subtitle data
5. **Uploads** processed MP4 files to Supabase Storage (`clips` bucket)
6. **Updates** clip records with `storage_path` for frontend download

## Deploy to Railway

1. Push this `railway-worker/` folder to a GitHub repo (or use Railway CLI)
2. Create a new Railway project → "Deploy from GitHub"
3. Set the **Root Directory** to `railway-worker`
4. Add these environment variables in Railway:

| Variable | Value |
|---|---|
| `SUPABASE_URL` | `https://ljgyuhxbqtauuybewfeq.supabase.co` |
| `SUPABASE_SERVICE_ROLE_KEY` | Your service role key (from Supabase dashboard) |
| `WORKER_SECRET` | A random secret string for auth (e.g., `openssl rand -hex 32`) |

5. Deploy! The worker will listen on port 8080.

## API

### POST /process
Processes all clips for a video.

```bash
curl -X POST https://your-railway-url.up.railway.app/process \
  -H "Authorization: Bearer YOUR_WORKER_SECRET" \
  -H "Content-Type: application/json" \
  -d '{"video_id": "uuid-here"}'
```

### GET /health
Health check endpoint.

## After deploying

Add the `WORKER_URL` and `WORKER_SECRET` secrets to your Lovable project so the edge function can trigger the worker.
