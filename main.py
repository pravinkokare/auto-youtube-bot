import asyncio
import json
import os
import re
import subprocess
import time
import urllib.request
import xml.etree.ElementTree as ET
import edge_tts
from google import genai
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.http import MediaFileUpload

# ---------------- CONFIG ----------------
TRENDS_RSS_URL = "https://trends.google.com/trending/rss?geo=IN"
USED_TOPICS_FILE = "used_topics.json"
VOICE = (
    "hi-IN-MadhurNeural"  # Change to "hi-IN-SwaraNeural" for female Hindi voice
)
PRIVACY_STATUS = os.getenv("YT_PRIVACY", "private")
GEMINI_MODELS = ["gemini-3.6-flash", "gemini-2.5-flash"]
# ----------------------------------------


def get_client():
  return genai.Client(api_key=os.environ["GEMINI_API_KEY"])


def call_gemini(client, prompt):
  last_err = None
  for model_name in GEMINI_MODELS:
    for attempt in range(3):
      try:
        return client.models.generate_content(
            model=model_name, contents=prompt
        )
      except Exception as e:
        last_err = e
        print(f"Gemini {model_name} attempt {attempt + 1} failed: {e}")
        time.sleep(5 * (attempt + 1))
  raise last_err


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
  raise RuntimeError("No fresh trending topics found.")


def generate_script_and_meta(client, topic):
  prompt = f"""
Create a punchy 25-to-35 second YouTube Short in Hindi explaining: "{topic}".
Return ONLY valid JSON (no markdown fences):
{{
  "title": "Catchy Hindi or Hinglish YouTube Shorts title under 65 chars #Shorts",
  "description": "2-sentence description in Hindi with 3 hashtags",
  "tags": ["hindi shorts", "trending", "facts", "tech", "Shorts"],
  "narration": "A crisp 60-to-75 word voiceover script in natural spoken Hindi (Devanagari script). Start with a strong hook in the first sentence. No emojis or stage directions.",
  "key_points": [
    "Short English/Hinglish point 1 (max 4 words)",
    "Short English/Hinglish point 2 (max 4 words)",
    "Short English/Hinglish point 3 (max 4 words)"
  ]
}}
"""
  resp = call_gemini(client, prompt)
  text = resp.text.strip()
  if text.startswith("```"):
    text = text.split("\n", 1)[1].rsplit("```", 1)[0].strip()
  return json.loads(text)


def generate_manim_code(client, topic, meta, duration_sec, error_feedback=""):
  fix_note = (
      "\nYour previous code failed with this error:\n"
      f"{error_feedback}\nFix it completely.\n"
      if error_feedback
      else ""
  )
  prompt = f"""
Write a valid Python Manim Community Edition script for a vertical 9:16 YouTube Short.
Topic: "{topic}"
On-screen key points (keep in English/Hinglish only): {meta["key_points"]}
Total animation duration must be approximately {duration_sec:.1f} seconds.
{fix_note}
Strict rules:
1. Start with: from manim import *
2. Define exactly one class: class ShortScene(Scene):
3. Set vertical framing right after imports:
   config.pixel_width = 720
   config.pixel_height = 1280
   config.frame_width = 9
   config.frame_height = 16
4. Do NOT use MathTex, Tex, LaTeX, Devanagari characters, or external files/images. Use ONLY Text() (ASCII/English/Hinglish), Rectangle(), Circle(), Arrow(), Line(), RoundedRectangle(), VGroup().
5. Animate smooth motion (FadeIn, Write, Create, Transform, GrowArrow, Shift, color highlights) matching the key points.
6. Return ONLY raw Python code. No markdown fences, no explanation.
"""
  resp = call_gemini(client, prompt)
  code = resp.text.strip()
  code = re.sub(r"^```python\s*|^```\s*|\s*```$", "", code).strip()
  return code


def write_fallback_scene(topic, meta, duration_sec):
  safe_topic = (
      topic.encode("ascii", "ignore").decode("ascii").replace('"', "'")[:32]
      or "Trending Topic"
  )
  points = [
      p.encode("ascii", "ignore").decode("ascii").replace('"', "'")[:30]
      for p in meta.get("key_points", [])[:3]
  ]
  if not points:
    points = ["Key Highlight 1", "Key Highlight 2", "Key Highlight 3"]
  wait_each = max(1.5, (duration_sec - 2.0) / max(1, len(points) + 1))
  return f"""from manim import *

config.pixel_width = 720
config.pixel_height = 1280
config.frame_width = 9
config.frame_height = 16

class ShortScene(Scene):
    def construct(self):
        self.camera.background_color = "#0f172a"
        title = Text("{safe_topic}", font_size=42, color=YELLOW).move_to(UP * 4)
        bar = RoundedRectangle(width=6.5, height=0.15, corner_radius=0.07, fill_color=RED, fill_opacity=1, stroke_width=0).next_to(title, DOWN, buff=0.35)
        self.play(FadeIn(title, shift=DOWN), Create(bar))
        self.wait({wait_each:.1f})
        y_positions = [1.5, -0.8, -3.1]
        for idx, pt in enumerate({points}):
            box = RoundedRectangle(width=7.5, height=1.5, corner_radius=0.2, fill_color="#1e293b", fill_opacity=1, stroke_color=BLUE, stroke_width=2).move_to(UP * y_positions[idx])
            txt = Text(pt, font_size=30, color=WHITE).move_to(box.get_center())
            self.play(GrowFromCenter(box), Write(txt))
            self.wait({wait_each:.1f})
        self.wait(1.0)
"""


def find_rendered_mp4(filename):
  for root, _, files in os.walk("media"):
    if filename in files:
      return os.path.join(root, filename)
  raise FileNotFoundError(f"Could not find rendered {filename}")


def render_manim_with_retry(client, topic, meta, duration_sec):
  error_log = ""
  for attempt in range(2):
    code = generate_manim_code(client, topic, meta, duration_sec, error_log)
    with open("scene.py", "w", encoding="utf-8") as f:
      f.write(code)
    result = subprocess.run(
        [
            "manim",
            "-ql",
            "--format=mp4",
            "scene.py",
            "ShortScene",
            "-o",
            "raw_anim.mp4",
        ],
        capture_output=True,
        text=True,
    )
    if result.returncode == 0:
      return find_rendered_mp4("raw_anim.mp4")
    error_log = (result.stderr or result.stdout)[-800:]
    print(f"Manim attempt {attempt + 1} failed, retrying with AI fix...")

  # Guaranteed fallback animation if AI code failed twice
  with open("scene.py", "w", encoding="utf-8") as f:
    f.write(write_fallback_scene(topic, meta, duration_sec))
  subprocess.run(
      [
          "manim",
          "-ql",
          "--format=mp4",
          "scene.py",
          "ShortScene",
          "-o",
          "raw_anim.mp4",
      ],
      check=True,
  )
  return find_rendered_mp4("raw_anim.mp4")


async def generate_voice(text, mp3_path):
  communicate = edge_tts.Communicate(text, VOICE)
  await communicate.save(mp3_path)


def get_audio_duration(mp3_path):
  res = subprocess.run(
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
  return float(res.stdout.strip())


def merge_audio_video(anim_mp4, voice_mp3, out_mp4):
  subprocess.run(
      [
          "ffmpeg",
          "-y",
          "-i",
          anim_mp4,
          "-i",
          voice_mp3,
          "-c:v",
          "libx264",
          "-c:a",
          "aac",
          "-shortest",
          "-pix_fmt",
          "yuv420p",
          out_mp4,
      ],
      check=True,
  )


def upload_to_youtube(mp4_path, meta):
  token_info = json.loads(os.environ["YT_TOKEN_JSON"])
  creds = Credentials.from_authorized_user_info(token_info)
  youtube = build("youtube", "v3", credentials=creds)
  body = {
      "snippet": {
          "title": meta["title"][:95],
          "description": meta["description"],
          "tags": meta.get("tags", ["hindi shorts", "Shorts"]),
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
  print(f"Uploaded! Video ID: {response['id']}")


def main():
  client = get_client()
  used = load_used_topics()
  topic = get_trending_topic(used)
  print(f"Topic: {topic}")

  meta = generate_script_and_meta(client, topic)
  print(f"Title: {meta['title']}")

  asyncio.run(generate_voice(meta["narration"], "voice.mp3"))
  duration = get_audio_duration("voice.mp3")

  anim_mp4 = render_manim_with_retry(client, topic, meta, duration)
  merge_audio_video(anim_mp4, "voice.mp3", "final.mp4")
  upload_to_youtube("final.mp4", meta)

  used.append(topic)
  save_used_topics(used)


if __name__ == "__main__":
  main()
