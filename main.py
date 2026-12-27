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

# All current free-tier Gemini models (newest/best for animation code first)
GEMINI_MODELS = [
    "gemini-helium",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.6-flash",
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
]
# ----------------------------------------


def get_client():
  return genai.Client(api_key=os.environ["GEMINI_API_KEY"])


def call_gemini(client, prompt):
  last_err = None
  for model_name in GEMINI_MODELS:
    for attempt in range(2):
      try:
        resp = client.models.generate_content(
            model=model_name, contents=prompt
        )
        print(f"Used model: {model_name}")
        return resp
      except Exception as e:
        last_err = e
        print(f"Model {model_name} attempt {attempt + 1} failed: {e}")
        # If 404 (not found / unavailable), skip straight to next model
        if "404" in str(e) or "NOT_FOUND" in str(e):
          break
        time.sleep(3)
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
5. Animate smooth, eye-catching motion (FadeIn, Write, Create, Transform, GrowArrow, Shift, color highlights, subtle pulsing/glowing borders) matching the key points.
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
