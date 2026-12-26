import asyncio
import glob
import json
import os
import random
import subprocess
import time
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
import edge_tts
from google import genai
from google.genai import errors
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

# ---------------- CONFIG ----------------
TRENDS_RSS_URL = "https://trends.google.com/trending/rss?geo=IN"
USED_TOPICS_FILE = "used_topics.json"
STOCK_CLIPS_DIR = "stock_clips"
VOICE = "en-IN-NeerjaNeural"
PRIVACY_STATUS = os.getenv("YT_PRIVACY", "private")
PIXABAY_API_KEY = os.getenv("PIXABAY_API_KEY", "").strip()
GEMINI_MODELS = [
    "gemini-3.6-flash",
    "gemini-2.5-flash",
]
# ----------------------------------------


def load_used_topics():
  if not os.path.exists(USED_TOPICS_FILE):
    return []
  with open(USED_TOPICS_FILE, "r", encoding="utf-8") as f:
    return json.load(f)


def save_used_topics(topics):
  with open(USED_TOPICS_FILE, "w", encoding="utf-8") as f:
    json.dump(topics[-200:], f, indent=2, ensure_ascii=False)


def get_trending_topic(used_topics):
  req = urllib.request.Request(
      TRENDS_RSS_URL, headers={"User-Agent": "Mozilla/5.0"}
  )
  with urllib.request.urlopen(req, timeout=20) as resp:
    xml_data = resp.read()
  root = ET.fromstring(xml_data)
  used_lower = {t.lower() for t in used_topics}

  for item in root.findall(".//item"):
    title = item.findtext("title", "").strip()
    if title and title.lower() not in used_lower:
      return title
  raise RuntimeError("No fresh trending topics found right now.")


def generate_script(topic, max_retries_per_model=3):
  client = genai.Client(api_key=os.environ["GEMINI_API_KEY"])
  prompt = f"""
Create a high-retention YouTube Short about today's trending topic: "{topic}".
Return ONLY valid JSON with this exact structure (no markdown fences):
{{
  "title": "Catchy YouTube Shorts title under 70 chars #Shorts",
  "description": "2-sentence SEO description with 3 hashtags",
  "tags": ["tag1", "tag2", "tag3", "Shorts"],
  "narration": "A crisp 90-to-110 word voiceover script. Start with a strong hook. No stage directions, no emojis.",
  "scenes": [
    "Simple 2-4 word stock video search query for scene 1 (e.g. city traffic night)",
    "Simple 2-4 word stock video search query for scene 2 (e.g. modern office screens)",
    "Simple 2-4 word stock video search query for scene 3 (e.g. people talking crowd)",
    "Simple 2-4 word stock video search query for scene 4 (e.g. sunrise over mountains)"
  ]
}}
"""

  last_error = None
  for model_name in GEMINI_MODELS:
    for attempt in range(max_retries_per_model):
      try:
        response = client.models.generate_content(
            model=model_name,
            contents=prompt,
            config={"response_mime_type": "application/json"},
        )
        text = (response.text or "").strip()
        if text.startswith("```"):
          text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
        return json.loads(text)
      except errors.APIError as e:
        last_error = e
        if e.code in (429, 503):
          wait_s = (2**attempt) + (0.25 * attempt)
          print(
              f"[{model_name}] Busy ({e.code}) on attempt"
              f" {attempt + 1}/{max_retries_per_model}; retrying in {wait_s:.1f}s..."
          )
          time.sleep(wait_s)
          continue
        raise

  raise RuntimeError(
      f"All Gemini models unavailable after retries for topic '{topic}':"
      f" {last_error}"
  )


def format_srt_time(seconds):
  ms = max(0, int(round(seconds * 1000)))
  hours = ms // 3600000
  ms %= 3600000
  minutes = ms // 60000
  ms %= 60000
  secs = ms // 1000
  millis = ms % 1000
  return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


async def generate_voice_and_subs(text, mp3_path, srt_path):
  print("Generating voiceover and subtitles...")
  communicate = edge_tts.Communicate(text, VOICE)
  submaker = edge_tts.SubMaker()
  with open(mp3_path, "wb") as audio_file:
    async for chunk in communicate.stream():
      if chunk["type"] == "audio":
        audio_file.write(chunk["data"])
      elif chunk["type"] == "WordBoundary":
        submaker.feed(chunk)

  srt_content = submaker.get_srt().strip()
  if not srt_content:
    duration = get_audio_duration(mp3_path) if os.path.exists(mp3_path) else 30.0
    clean_text = " ".join(text.split())
    srt_content = (
        f"1\n00:00:00,000 --> {format_srt_time(duration)}\n{clean_text}\n"
    )

  with open(srt_path, "w", encoding="utf-8") as sub_file:
    sub_file.write(srt_content + "\n")


def _clean_query(query_text):
  words = [
      w.strip(".,!?:;\"'()[]{}").lower()
      for w in query_text.split()
  ]
  kept = [w for w in words if w.isalpha() and len(w) > 1]
  return " ".join(kept[:4]) if kept else "abstract motion background"


def _download_pixabay_clip(query, raw_mp4_path):
  if not PIXABAY_API_KEY:
    return False
  q = urllib.parse.quote(_clean_query(query))
  url = (
      f"https://pixabay.com/api/videos/?key={PIXABAY_API_KEY}"
      f"&q={q}&per_page=5&safesearch=true"
  )
  req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
  with urllib.request.urlopen(req, timeout=20) as resp:
    data = json.loads(resp.read().decode("utf-8"))

  hits = data.get("hits") or []
  if not hits:
    return False

  hit = random.choice(hits[:3])
  videos = hit.get("videos") or {}
  for size_key in ("medium", "large", "small"):
    info = videos.get(size_key) or {}
    video_url = info.get("url")
    if video_url:
      v_req = urllib.request.Request(
          video_url, headers={"User-Agent": "Mozilla/5.0"}
      )
      with urllib.request.urlopen(v_req, timeout=35) as v_resp:
        content = v_resp.read()
      if len(content) > 50000:
        with open(raw_mp4_path, "wb") as f:
          f.write(content)
        return True
  return False


def _pick_local_stock_clip():
  if not os.path.isdir(STOCK_CLIPS_DIR):
    return None
  candidates = []
  for ext in ("*.mp4", "*.mov", "*.webm"):
    candidates.extend(glob.glob(os.path.join(STOCK_CLIPS_DIR, ext)))
  return random.choice(candidates) if candidates else None


def _prepare_scene_clip(scene_query, index, clip_duration, out_clip_path):
  """Downloads or selects a real video clip and formats it to vertical 720x1280."""
  raw_path = f"raw_scene_{index}.mp4"
  source_video = None

  try:
    if _download_pixabay_clip(scene_query, raw_path):
      source_video = raw_path
  except Exception as e:
    print(f"Scene {index + 1} Pixabay fetch skipped ({e}).")

  if not source_video:
    source_video = _pick_local_stock_clip()

  vf = (
      "scale=720:1280:force_original_aspect_ratio=increase,"
      "crop=720:1280,fps=30,format=yuv420p"
  )

  if source_video:
    print(f"Scene {index + 1}: using real video clip ({source_video})")
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-stream_loop",
            "-1",
            "-i",
            source_video,
            "-t",
            f"{clip_duration:.2f}",
            "-vf",
            vf,
            "-an",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            out_clip_path,
        ],
        check=True,
    )
  else:
    print(f"Scene {index + 1}: no stock video found, generating dark gradient clip.")
    colors = ["0x0f172a", "0x1e1b4b", "0x042f2e", "0x27130c"]
    bg = colors[index % len(colors)]
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"color=c={bg}:s=720x1280:r=30:d={clip_duration:.2f}",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-pix_fmt",
            "yuv420p",
            out_clip_path,
        ],
        check=True,
    )


def get_audio_duration(mp3_path):
  result = subprocess.run(
      [
          "ffprobe",
          "-v",
          "error",
          "-show_entries",
          "format=duration",
          "-of",
          "default=noprint_wrappers=1:nokey=1",
          mp3_path,
      ],
      capture_output=True,
      text=True,
      check=True,
  )
  return float(result.stdout.strip())


def build_video(scenes, mp3_path, srt_path, out_mp4):
  duration = get_audio_duration(mp3_path)
  per_scene = duration / len(scenes)

  clip_paths = []
  for i, scene_query in enumerate(scenes):
    clip_path = f"clip_{i}.mp4"
    _prepare_scene_clip(scene_query, i, per_scene, clip_path)
    clip_paths.append(clip_path)

  with open("concat.txt", "w", encoding="utf-8") as f:
    for c in clip_paths:
      f.write(f"file '{c}'\n")

  print("Merging clips, voiceover, and subtitles...")
  subtitle_filter = ""
  if os.path.exists(srt_path) and os.path.getsize(srt_path) > 0:
    subtitle_filter = (
        f",subtitles={srt_path}:force_style='FontSize=18,PrimaryColour=&H00FFFFFF,"
        "OutlineColour=&H00000000,BorderStyle=1,Outline=2,Alignment=2,MarginV=80'"
    )

  cmd = [
      "ffmpeg",
      "-y",
      "-f",
      "concat",
      "-safe",
      "0",
      "-i",
      "concat.txt",
      "-i",
      mp3_path,
      "-vf",
      f"scale=720:1280{subtitle_filter}",
      "-c:v",
      "libx264",
      "-preset",
      "veryfast",
      "-c:a",
      "aac",
      "-shortest",
      "-pix_fmt",
      "yuv420p",
      out_mp4,
  ]
  subprocess.run(cmd, check=True)


def upload_to_youtube(mp4_path, meta):
  print("Uploading video to YouTube...")
  token_info = json.loads(os.environ["YT_TOKEN_JSON"])
  creds = Credentials.from_authorized_user_info(token_info)
  youtube = build("youtube", "v3", credentials=creds)

  body = {
      "snippet": {
          "title": meta["title"][:95],
          "description": meta["description"],
          "tags": meta.get("tags", ["Shorts"]),
          "categoryId": "22",
      },
      "status": {
          "privacyStatus": PRIVACY_STATUS,
          "selfDeclaredMadeForKids": False,
      },
  }
  media = MediaFileUpload(mp4_path, chunksize=-1, resumable=True)
  request = youtube.videos().insert(
      part="snippet,status", body=body, media_body=media
  )
  response = None
  while response is None:
    _, response = request.next_chunk()
  print(f"Uploaded successfully! Video ID: {response['id']}")


def main():
  used = load_used_topics()
  topic = get_trending_topic(used)
  print(f"Selected trending topic: {topic}")

  try:
    meta = generate_script(topic)
  except RuntimeError as e:
    print(f"Skipping run due to Gemini unavailability: {e}")
    return

  print(f"Title: {meta['title']}")

  asyncio.run(
      generate_voice_and_subs(meta["narration"], "voice.mp3", "subs.srt")
  )

  scenes = meta["scenes"][:4]
  build_video(scenes, "voice.mp3", "subs.srt", "final.mp4")
  upload_to_youtube("final.mp4", meta)

  used.append(topic)
  save_used_topics(used)


if __name__ == "__main__":
  main()
