import asyncio
import json
import os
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
from PIL import Image, ImageDraw, ImageFont

# ---------------- CONFIG ----------------
TRENDS_RSS_URL = "https://trends.google.com/trending/rss?geo=IN"
USED_TOPICS_FILE = "used_topics.json"
VOICE = "en-IN-NeerjaNeural"
PRIVACY_STATUS = os.getenv("YT_PRIVACY", "private")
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
    "Visual prompt 1 (vertical 9:16, cinematic, no text)",
    "Visual prompt 2 (vertical 9:16, cinematic, no text)",
    "Visual prompt 3 (vertical 9:16, cinematic, no text)",
    "Visual prompt 4 (vertical 9:16, cinematic, no text)"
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


def generate_scene_image(prompt, out_path, index, fallback_title):
  print(f"Generating scene image {index}...")
  try:
    encoded = urllib.parse.quote(prompt)
    url = (
        f"https://image.pollinations.ai/prompt/{encoded}"
        "?width=720&height=1280&nologo=true"
    )
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
      data = resp.read()
    if len(data) > 5000:
      with open(out_path, "wb") as f:
        f.write(data)
      return
  except Exception as e:
    print(f"Image {index} API failed ({e}), using fallback slide.")

  img = Image.new("RGB", (720, 1280), color=(18, 22, 34))
  draw = ImageDraw.Draw(img)
  try:
    font = ImageFont.truetype(
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf", 44
    )
  except Exception:
    font = ImageFont.load_default()
  draw.text((60, 560), fallback_title[:40], fill=(245, 245, 245), font=font)
  img.save(out_path)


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


def build_video(images, mp3_path, srt_path, out_mp4):
  print("Building video clips...")
  duration = get_audio_duration(mp3_path)
  per_scene = duration / len(images)
  fps = 30
  frames = int(per_scene * fps) + 1

  clip_paths = []
  for i, img in enumerate(images):
    clip = f"clip_{i}.mp4"
    clip_paths.append(clip)
    vf = (
        f"scale=720:1280:force_original_aspect_ratio=increase,crop=720:1280,"
        f"zoompan=z='min(zoom+0.0008,1.12)':d={frames}:x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':s=720x1280:fps={fps}"
    )
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-loop",
            "1",
            "-i",
            img,
            "-vf",
            vf,
            "-t",
            f"{per_scene:.2f}",
            "-c:v",
            "libx264",
            "-pix_fmt",
            "yuv420p",
            clip,
        ],
        check=True,
    )

  with open("concat.txt", "w", encoding="utf-8") as f:
    for c in clip_paths:
      f.write(f"file '{c}'\n")

  print("Merging audio, subtitles, and video...")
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
  ]
  if os.path.exists(srt_path) and os.path.getsize(srt_path) > 0:
    cmd += [
        "-vf",
        f"subtitles={srt_path}:force_style='FontSize=18,PrimaryColour=&H00FFFFFF,OutlineColour=&H00000000,BorderStyle=1,Outline=2,Alignment=2,MarginV=80'",
    ]
  cmd += [
      "-c:v",
      "libx264",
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

  img_paths = []
  for i, scene_prompt in enumerate(meta["scenes"][:4]):
    path = f"scene_{i}.jpg"
    generate_scene_image(scene_prompt, path, i, topic)
    img_paths.append(path)

  build_video(img_paths, "voice.mp3", "subs.srt", "final.mp4")
  upload_to_youtube("final.mp4", meta)

  used.append(topic)
  save_used_topics(used)


if __name__ == "__main__":
  main()
