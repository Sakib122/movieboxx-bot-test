import os
import asyncio
import datetime
import random
import uvicorn
import time
import aiohttp
import hmac
import hashlib
import urllib.parse
import secrets
import random
import html  # 🏷️ গ্রুপ-সার্চে ইউজারের নাম মেনশন করার সময় HTML-escape (নামে <>& থাকলেও ক্যাপশন ভাঙবে না)
import re
import json
import math
import difflib  # 🔔 মুভি অ্যালার্ট ম্যাচিং — টাইটেল fuzzy-compare (stdlib, নতুন ফিচার)

# ==========================================
# 🛑 FIX FOR EVENT LOOP ERROR
# ==========================================
try:
    asyncio.get_running_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())
# ==========================================

from fastapi import FastAPI, Body, Request, Depends, HTTPException, status, Response
from fastapi.responses import HTMLResponse, StreamingResponse, RedirectResponse, FileResponse, JSONResponse
from fastapi.encoders import jsonable_encoder  # 🆕 আজকের-আপলোড কাউন্ট (X-Total-Count হেডার) সহ JSON রেসপন্স
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware  # 💰 ব্যান্ডউইথ-সেভ
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command, StateFilter
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.fsm.storage.base import StorageKey  # 🆕 ব্যাচ-ডিবাউন্স টাস্কে FSM-কনটেক্সট পুনর্গঠনে লাগে
from aiogram.dispatcher.middlewares.base import BaseMiddleware
from aiogram.types import ErrorEvent
from aiogram.exceptions import TelegramRetryAfter, TelegramAPIError, TelegramForbiddenError

from motor.motor_asyncio import AsyncIOMotorClient
from bson import ObjectId
from pydantic import BaseModel

# ==========================================
# 1. Configuration & Global Variables
# ==========================================
TOKEN = os.getenv("BOT_TOKEN")
MONGO_URL = os.getenv("MONGO_URI")
OWNER_ID = int(os.getenv("ADMIN_ID", "0"))
APP_URL = os.getenv("APP_URL")
CHANNEL_ID = os.getenv("CHANNEL_ID", "-1003904328439") 
ADMIN_PASS = os.getenv("ADMIN_PASS", "admin123")
BOT_USERNAME = os.getenv("BOT_USERNAME", "MovieeBoxx_Bot")

LOG_CHANNEL_ID = os.getenv("LOG_CHANNEL_ID", "-1004462840114")

# ==========================================
# 💰 ডিফল্ট অ্যাড কনফিগ (Adsterra + Monetag)
# বট প্রথমবার চালু হলে এই লিংকগুলো অটোমেটিক DB-তে বসে যাবে।
# পরে /addlink বা /dellink দিয়ে যেকোনো সময় বদলানো যাবে।
# ==========================================
DEFAULT_DIRECT_LINKS = [
    "https://asiafilm.org/4/1952b9f3548cd57e994e610fde24e41f",   # Normal Direct Link 1
    "https://asiafilm.org/4/7ef304669bcfc15f3404e1a5e5dcf1ba",   # Normal Direct Link 2
    "https://asiafilm.org/4/dd496e8de5fdbe10f2ccf3defc93c342",   # Normal Direct Link 3
    "https://uplcm.com/4/10918781",                              # Normal Direct Link 4
    "https://uplcm.com/4/12080503",                              # Normal Direct Link 5
]
DEFAULT_ADULT_DIRECT_LINKS = [
    "https://auctionr.org/4/1b6df569ebc094e3e8e592d2fd017b4f",   # Adult Direct Link 1
    "https://auctionr.org/4/ae2d07d4c0488d06e6aec709d40d437f",   # Adult Direct Link 2
    "https://auctionr.org/4/ef5b10414fe8fdd3f602e74bcdd4225c",   # Adult Direct Link 3
]

def pick_random_link(links, last_served=None):
    """🎲 র‍্যান্ডম পিক — পুল থেকে র‍্যান্ডম লিংক; সর্বশেষ দেখানো লিংকটি পরপর দুইবার যাবে না।"""
    if not links: return None
    pool = [u for u in links if u != last_served]
    if not pool: pool = list(links)
    try: return random.choice(pool)
    except Exception: return pool[0]

def is_adult_movie(m):
    """🎯 অ্যাডাল্ট ডিটেকশন — মুভির টাইটেলে '18+' লেখা থাকলে অ্যাডাল্ট (অ্যাডাল্ট ডাইরেক্ট লিংক যাবে);
    না থাকলে নরমাল। পুরনো মুভিগুলোর জন্য 'Adult Content' ক্যাটাগরিও ধরা হয়।"""
    try:
        if "Adult Content" in (m.get("categories") or []): return True
        return "18+" in (m.get("title") or "").upper()
    except Exception:
        return False

# 🔞 অ্যাডাল্ট-মঙ্গো-ফিল্টার (is_adult_movie() এর সেম নিয়ম, কোয়েরি-আকারে):
# মালিকের রিপোর্ট অনুযায়ী নরমাল মুভি দেখতে দেখতে ফিডে অ্যাডাল্ট মুভি ঢুকে যাচ্ছিল —
# এখন Home ফিড / ট্রেন্ডিং / রিসেন্ট / সারপ্রাইজ / সার্চ — সব নরমাল জায়গা থেকে অ্যাডাল্ট বাদ।
# অ্যাডাল্ট মুভি দেখা যাবে শুধু "Adult Content" ক্যাটাগরিতে (অ্যাপে এজ-ভেরিফাই গেটের পরে) ও 18+ চ্যানেলে।
ADULT_MATCH_OR = [{"categories": "Adult Content"}, {"title": {"$regex": r"18\+", "$options": "i"}}]

# 300x250 ব্যানার অ্যাড (Web App Home + অ্যাড মোডালে দেখাবে)
BANNER_AD_JS = """<script>
  atOptions = {
    'key' : '091649489016302f51dd722fff20f22b',
    'format' : 'iframe',
    'height' : 250,
    'width' : 300,
    'params' : {}
  };
</script>
<script src="https://bicea.org/22/091649489016302f51dd722fff20f22b"></script>"""

# 320x50 ব্যানার অ্যাড (মুভি ডিটেইল/ডাউনলোড পপ-আপে, কোয়ালিটি বাটনের নিচে)
BANNER_AD_JS_320 = """<script>
  atOptions = {
    'key' : 'a19161feecb13d6d32cfa3a7f599f5a2',
    'format' : 'iframe',
    'height' : 50,
    'width' : 320,
    'params' : {}
  };
</script>
<script src="https://bicea.org/22/a19161feecb13d6d32cfa3a7f599f5a2"></script>"""

# 300x250 অ্যাডাল্ট ব্যানার (১৮+ মুভির ডিটেইল পপ-আপে দেখাবে)
BANNER_AD_JS_ADULT = """<script>
  atOptions = {
    'key' : 'f1ac37c4ab0a5dab60781b14dd5696bb',
    'format' : 'iframe',
    'height' : 250,
    'width' : 300,
    'params' : {}
  };
</script>
<script src="https://brijmohan.org/22/f1ac37c4ab0a5dab60781b14dd5696bb"></script>"""

# 🚫 18+ মুভির জন্য ছোট 320x50 অ্যাডাল্ট ব্যানার (স্টিকি টপ বার + ডিটেইলস + ডাউনলোড পপ-আপে)
BANNER_AD_JS_320_ADULT = """<script>
  atOptions = {
    'key' : 'f96407c772e15f558541667b8d868edc',
    'format' : 'iframe',
    'height' : 50,
    'width' : 320,
    'params' : {}
  };
</script>
<script src="https://brijmohan.org/22/f96407c772e15f558541667b8d868edc"></script>"""

def _banner_conf(js: str):
    """🧩 JS ব্যানার স্ট্রিং থেকে (key/src/width/height) বের করে — ওয়েব অ্যাপ JS দিয়ে ফিডের ভেতরে
    iframe আকারে ব্যানার বসাতে (innerHTML দিলে <script> চলে না, তাই iframe.srcdoc ব্যবহার হয়)"""
    try:
        key = re.search(r"'key'\s*:\s*'([^']+)'", js).group(1)
        h = int(re.search(r"'height'\s*:\s*(\d+)", js).group(1))
        w = int(re.search(r"'width'\s*:\s*(\d+)", js).group(1))
        src = re.search(r'src="([^"]+)"', js).group(1)
        return {"w": w, "h": h, "key": key, "src": src}
    except Exception:
        return None

BANNER_300_CONF = _banner_conf(BANNER_AD_JS)
BANNER_320_CONF = _banner_conf(BANNER_AD_JS_320)
BANNER_ADULT_CONF = _banner_conf(BANNER_AD_JS_ADULT)
BANNER_320_ADULT_CONF = _banner_conf(BANNER_AD_JS_320_ADULT)

bot = Bot(token=TOKEN)
dp = Dispatcher(storage=MemoryStorage())

# ==========================================
# 🛡️ স্ট্যাবিলিটি-লেয়ার ১: ডুপ্লিকেট-আপডেট গার্ড
# নেটওয়ার্ক-ফ্ল্যাপ / বট-রিস্টার্টের সময় Telegram একই আপডেট দুইবার দিতে পারে —
# ফলে "পোস্টার পাঠান" স্টাইলের প্রম্পট দুইবার চলে আসত (মালিকের রিপোর্ট ফিক্স)।
# একই update_id দ্বিতীয়বার এলে চুপচাপ স্কিপ — একবারই প্রসেস হয়।
# ==========================================
class UpdateDedupMiddleware(BaseMiddleware):
    _seen: set = set()
    async def __call__(self, handler, event, data):
        try:
            uid = getattr(event, "update_id", None)
            if uid is None:
                return await handler(event, data)
            if uid in UpdateDedupMiddleware._seen:
                print(f"♻️ Duplicate update {uid} skipped (already processed)")
                return
            UpdateDedupMiddleware._seen.add(uid)
            # মেমরি-গার্ড: সেট বড় হলে পুরনো আইডি ফেলে দিই
            if len(UpdateDedupMiddleware._seen) > 10000:
                UpdateDedupMiddleware._seen = set(list(UpdateDedupMiddleware._seen)[-3000:])
        except Exception:
            pass
        return await handler(event, data)

dp.update.outer_middleware(UpdateDedupMiddleware())

# ==========================================
# 🛡️ স্ট্যাবিলিটি-লেয়ার ২: গ্লোবাল এরর-হ্যান্ডলার
# যেকোনো হ্যান্ডলারে এক্সেপশন হলে আগে বট পুরোপুরি চুপ হয়ে যেত —
# ইউজার কিছুই পেত না, বাটনে অসীম স্পিনার ঘুরত ("বাটন কাজ করছে না")।
# এখন এরর লগ হবে, বট তবুও পরের মেসেজে স্বাভাবিক চলবে।
# ==========================================
@dp.error()
async def global_error_handler(event: ErrorEvent) -> bool:
    print(f"⛔ Update {getattr(event.update, 'update_id', '?')} error → {type(event.exception).__name__}: {event.exception}")
    return True

app = FastAPI()
security = HTTPBasic()

app.add_middleware(
    CORSMiddleware, 
    allow_origins=["*"], 
    allow_credentials=True, 
    allow_methods=["*"], 
    allow_headers=["*"]
)
# 💰 ব্যান্ডউইথ-সেভ: HTML/JSON রেসপন্স gzip দিয়ে ৭৫-৮৫% ছোট হয়ে যায় — Render-এর ৫GB কম কাটে
app.add_middleware(GZipMiddleware, minimum_size=1024)

client = AsyncIOMotorClient(MONGO_URL)
db = client['movie_database']

admin_cache = set([OWNER_ID]) 
banned_cache = set() 

CATEGORIES = ["Bangla", "Bangla Dubbed", "Hindi Dubbed", "English", "K-Drama", "Anime", "Horror", "Web Series", "Adult Content"]

# কিউ সিস্টেম যোগ করা হলো (একসাথে একাধিক ব্রডকাস্ট রান করে বট যেন হ্যাং না করে)
broadcast_queue = asyncio.Queue()

# ==========================================
# 2. FSM States
# ==========================================
class AdminStates(StatesGroup):
    waiting_for_bcast = State()
    waiting_for_reply = State()
    waiting_for_photo = State()
    waiting_for_title = State()
    waiting_for_quality = State() 
    waiting_for_year = State()
    # 🆕 মাল্টি-কোয়ালিটি আপলোড: একই পোস্টে একাধিক ফাইল+কোয়ালিটি যোগ করার ধাপ
    waiting_for_more_file = State()
    waiting_for_more_quality = State()
    waiting_for_cats = State()
    # 🆕 মালিকের নতুন মুভি-আপলোড সিস্টেম (ওদের বটের মতো, বাট আমাদের স্টাইলে):
    waiting_for_ntype = State()          # ফাইল পাওয়ার পর "মুভি নাকি ওয়েব সিরিজ?"
    waiting_for_more_files_auto = State() # মুভি-মোড: আরও কোয়ালিটি-ফাইল (অটো-ডিটেক্ট লুপ) → "পরবর্তীতে যান"
    # 🆕 কম্বাইন্ড মোড (ওয়েব সিরিজ): ফুল সিজন/পার্ট একটাই ভিডিওতে — ফাইল → লেবেল মালিক নিজে লিখবে
    waiting_for_combine_choice = State()  # ক্যাটাগরির পরে: আলাদা এপিসোড নাকি কম্বাইন্ড?
    waiting_for_combined_file = State()   # কম্বাইন্ড ভিডিও শেয়ার করুন
    waiting_for_combined_label = State()  # শেয়ার করা ফাইলের লেবেল লিখুন (যেমন: EP 1-10, Season 1 Combined)
    waiting_for_upc_photo = State()
    waiting_for_upc_title = State()
    waiting_for_upc_date = State()
    waiting_for_photoid = State()
    # 🆕 শিডিউল-সিস্টেম (মালিকের নতুন নির্দেশ): "শিডিউল করুন" → মিনিট নিজের মতো বসানোর ধাপ
    waiting_for_sched_dest = State()      # মিনিট বাছাই → ব্রডকাস্ট নাকি লগ, সেই ধাপ
    waiting_for_sched_custom = State()

# ==========================================
# 3. Database Initialization & Caching
# ==========================================
async def load_admins():
    admin_cache.clear()
    admin_cache.add(OWNER_ID)
    async for admin in db.admins.find():
        admin_cache.add(admin["user_id"])

async def load_banned_users():
    banned_cache.clear()
    async for b_user in db.banned.find():
        banned_cache.add(b_user["user_id"])

async def init_db():
    await db.movies.create_index([("title", "text")])
    await db.movies.create_index("title")
    await db.movies.create_index("created_at")
    await db.movies.create_index("categories")
    await db.auto_delete.create_index("delete_at")
    await db.users.create_index("joined_at")
    await db.users.create_index("last_active")
    await db.payments.create_index("trx_id", unique=True)
    # 🎯 নতুন ইউজারের পেন্ডিং ফাইল ডেলিভারি (START চাপলেই অ্যাড দেখা ফাইল পাঠানো হয়)
    await db.pending_files.create_index("user_id")
    # 🗳️ রেটিং পোল (মুভির টাইটেল অনুযায়ী সব পার্ট শেয়ার করে) — ইউনিক ইনডেক্স: এক ইউজার এক ভোট
    await db.votes.create_index([("title", 1), ("uid", 1)], unique=True)
    await db.votes.create_index("title")
    # 🏷️ সিরিজ ট্যাগ (NEW/END): টাইটেল-ভিত্তিক ট্যাগ কালেকশন — এক টাইটেলে একটাই ট্যাগ (নতুন ফিচার, আগের সব অক্ষত)
    await db.series_tags.create_index("title", unique=True)
    # 👁 ভিউ কাউন্টার (রিপোর্ট ফিক্স #1): ডাউনলোড আর ভিউ এখন আলাদা —
    # movie_views = কোন ইউজার কোন পোস্ট কোন দিন খুলল (১ ইউজার × ১ পোস্ট × ১ দিন = ১ ভিউ)
    # movies.views = আসল ভিউ কাউন্ট; movies.clicks = ডাউনলোড কাউন্ট (আগের মতোই, ধরা হয়নি)
    await db.movie_views.create_index([("uid", 1), ("movie_id", 1), ("day", 1)], unique=True)
    await db.movie_views.create_index("day")
    # 🕒 দেখার হিস্ট্রি (নতুন ফিচার): ইউজারভিত্তিক সর্বশেষ দেখা মুভি — মিনি-অ্যাপের History ট্যাব + হোম-স্ট্রিপ
    await db.view_history.create_index([("uid", 1), ("updated_at", -1)])
    # 🔔 মুভি অ্যালার্ট (নতুন ফিচার): আসন্ন মুভিতে "Alert দিন" চাপলে জমে; মুভি আপলোড হতেই ম্যাচ করে নোটিফিকেশন যায়
    await db.movie_alerts.create_index([("uid", 1), ("upc_id", 1)], unique=True)
    await db.movie_alerts.create_index("title_norm")
    # 📩 মুভি রিকোয়েস্ট (নতুন ফিচার): ইউজারের চাওয়া মুভি — অ্যাডমিন প্যানেলের "রিকোয়েস্ট" ট্যাবে দেখা যায়
    await db.movie_requests.create_index([("status", 1), ("created_at", -1)])
    # 📢 ব্রডকাস্ট-ম্যানেজার (মালিকের নতুন নির্দেশ): প্রতিটা ব্রডকাস্ট-রেকর্ড + ২৪ ঘণ্টার auto-purge ইনডেক্স
    await db.broadcasts.create_index([("created_at", -1)])
    await db.broadcasts.create_index("expires_at")
    # ⏰ শিডিউল-সিস্টেম (মালিকের নতুন ফিচার): শিডিউল করা আপলোড — সময় হলে অটো-পাবলিশ (সিরিয়াল কিউ)
    await db.scheduled_posts.create_index([("status", 1), ("created_at", 1)])
    await db.scheduled_posts.create_index("publish_at")
    # 🛠 ম্যানেজমেন্ট-ট্যাব + ৭-দিন অটো-ক্লিনের ইভেন্ট-ইনডেক্স
    await db.stat_events.create_index([("kind", 1), ("at", -1)])
    # 📌 পিন করা মুভি (নতুন ফিচার): অ্যাডমিন প্যানেল থেকে পিন করলে মিনি-অ্যাপের "পিন করা মুভি" স্লাইডারে বসে (সর্বোচ্চ ৫)
    await db.pinned_movies.create_index("title", unique=True)
    # 🛡️ সার্ভার-সাইড অ্যাড গেট (PC/DevTools বাইপাস বন্ধ): গেট যাচাই + ফানেল স্ট্যাটের ইনডেক্স
    # 🛡️ ক্র্যাশ-প্রুফ: পুরনো ডাটাবেজে ইনডেক্স কনফ্লিক্ট হলেও বট বন্ধ হবে না — /start সবসময় বেঁচে থাকবে
    try:
        await db.ad_gates.create_index([("uid", 1), ("started_at", -1)])
        await db.ad_gates.create_index([("movie_id", 1), ("status", 1), ("verified_at", -1)])
        # 🧹 ৭ দিনের স্ট্যাটস সিস্টেম (মালিকের নির্দেশ): ৭ দিন পুরনো গেট-লগ নিজে নিজে মুছে ফ্রেশ শুরু —
        # পুরনো ১৪-দিনের ইনডেক্স থাকলে ড্রপ করে ৭-দিনের নতুন করে দেওয়া হচ্ছে
        try: await db.ad_gates.drop_index("started_at_1")
        except Exception: pass
        await db.ad_gates.create_index("started_at", expireAfterSeconds=60*60*24*7)  # ৭ দিন পর মঙ্গো-নিজেও অটো-ক্লিন (ব্যাকআপ)
    except Exception as e:
        print(f"⚠️ ad_gates index warning — বট তবুও চলবে: {e}")

# ==========================================
# 👁 ভিউ-সিস্টেম — 🆕 ২১শ রাউন্ড (মালিকের হুকুম: "ভিউগুলো রিয়েল না ফেক? রিয়েল ভিউ বসাও"):
#   ১) ১০০% রিয়েল ভিউ: ১ ইউজার × ১ পোস্ট × ১ দিন = ১ ভিউ (/api/web/view + movie_views) —
#      পোস্টারে ক্লিক করলে আজকের ১ কাউন্ট; আবার ক্লিকে আর কাউন্ট নয়; কাল ক্লিক করলে আবার ১
#   ২) 🛠 ফেক-সিড সম্পূর্ণ বাদ: আগে প্রতি রিস্টার্টে ০/০ পুরনো পোস্টে random ১০-৩০ ভিউ বসাত —
#      এখন আর কোনো ভুয়া ভিউ যোগ হবে না
#   ৩) আগের এক-বারের সংশোধন (ভিউ = ডাউনলোড সমান) view_fix_v2_done ফ্ল্যাগে একবারই চলেছে —
#      পুরনো সংখ্যা তেমনই থাকবে, এরপর শুধু রিয়েল ভিউ জমবে
#   ৪) ডাউনলোড (clicks) ১০০% অক্ষত — কোথাও স্পর্শ করা হয় না
# ==========================================
async def backfill_movie_views():
    """👁 মালিকের ২১শ রাউন্ড হুকুম: ভিউ **১০০% রিয়েল** হবে —
    • ১ ইউজার × ১ পোস্ট × ১ দিন = ১ ভিউ (movie_views কালেকশন, /api/web/view রুট) — আজ ক্লিক
      করলে ১ কাউন্ট, আবার ক্লিক করলে আর কাউন্ট হবে না, কাল ক্লিক করলে আবার কাউন্ট হবে;
    • 🛠 ফেক-সিড সম্পূর্ণ বাদ: আগে প্রতি রিস্টার্টে ০/০ পুরনো পোস্টে random ১০-৩০ ভিউ বসাত —
      এটাই "ভিউ ফেক" কমপ্লেইনের উৎস। এখন আর কোনো ভুয়া ভিউ যোগ হবে না;
    • আগের এক-বারের সংশোধন (ভিউ = ডাউনলোড সমান) একবারই চলেছে (view_fix_v2_done ফ্ল্যাগ) —
      পুরনো সংখ্যা তেমনই থাকবে, এরপর শুধু রিয়েল ভিউ জমবে।"""
    try:
        already_done = bool(await db.settings.find_one({"id": "view_fix_v2_done"}))
        if not already_done:
            # এক-বারের সংশোধন (যদি আগে কোনো কারণে না চলে থাকে): পুরনো পোস্টে ভিউ = ডাউনলোড সমান
            now = datetime.datetime.utcnow()
            corrected = 0
            async for m in db.movies.find({}, {"clicks": 1, "views": 1, "created_at": 1}):
                clicks = m.get("clicks", 0) or 0
                views = m.get("views", 0) or 0
                created = m.get("created_at")
                if not (bool(created) and (now - created) > datetime.timedelta(hours=24)):
                    continue  # নতুন আপলোড — রিয়েল ভিউ নিজেই জমবে
                if clicks > 0 and views != clicks:
                    await db.movies.update_one({"_id": m["_id"]}, {"$set": {"views": clicks}})
                    corrected += 1
            await db.settings.update_one(
                {"id": "view_fix_v2_done"},
                {"$set": {"done_at": now, "rule": "views=clicks (এক-বারের সংশোধন; এরপর ১০০% রিয়েল ভিউ)"}},
                upsert=True,
            )
            print(f"✅ View fix (এক-বারের): পুরনো পোস্টে ভিউ = ডাউনলোড সমান — corrected={corrected}।")
        print("👁 ভিউ-সিস্টেম: ১০০% রিয়েল — ১ ইউজার × ১ পোস্ট × ১ দিন = ১ ভিউ (ফেক-সিড বাদ)।")
    except Exception as e:
        print(f"⚠️ view backfill warning — বট তবুও চলবে: {e}")

async def get_setting(key, default=None):
    """⚙️ সেটিং রিডার — ad_wait / ad_count / banners সব এক জায়গা থেকে"""
    try:
        cfg = await db.settings.find_one({"id": key})
        if not cfg: return default
        if "value" in cfg: return cfg["value"]
        return cfg
    except Exception:
        return default

# 💰 অ্যাড সেটিং সিড: DB খালি থাকলে ডিফল্ট Adsterra/Monetag লিংক + সেটিং বসিয়ে দেয়
# (অ্যাডমিন নিজে লিংক বসালে তার লিংকই থাকবে, ওভাররাইট করবে না)
async def seed_default_ads():
    try:
        # 🛡️ মালিকের রিপোর্ট ফিক্স: আগে links তালিকা খালি থাকলেও রিস্টার্টে ডিফল্ট লিংক ফিরে বসে যেত —
        # ফলে প্যানেল থেকে মুছে ফেলা অ্যাডাল্ট লিংক বট-রিস্টার্টের পর আবার চালু হয়ে যেত!
        # এখন: সেটিং-ডকুমেন্ট একদম না থাকলে (নতুন DB) তবেই ডিফল্ট বসবে; অ্যাডমিন খালি করে দিলে সেটাই ফাইনাল।
        dl_cfg = await db.settings.find_one({"id": "direct_links"})
        if not dl_cfg:
            await db.settings.update_one({"id": "direct_links"}, {"$set": {"links": DEFAULT_DIRECT_LINKS}}, upsert=True)
            print(f"💰 Seeded {len(DEFAULT_DIRECT_LINKS)} default direct ad links.")
        adl_cfg = await db.settings.find_one({"id": "adult_direct_links"})
        if not adl_cfg:
            await db.settings.update_one({"id": "adult_direct_links"}, {"$set": {"links": DEFAULT_ADULT_DIRECT_LINKS}}, upsert=True)
            print(f"🔴 Seeded {len(DEFAULT_ADULT_DIRECT_LINKS)} default adult direct links.")
        # 🎲 র‍্যান্ডম অ্যাড সিস্টেম মাইগ্রেশন (একবারই চলে): নতুন নরমাল ৫টা + অ্যাডাল্ট ৩টা ডাইরেক্ট লিংক
        # পুলে যোগ হয় ($addToSet — যেগুলো আগে থেকেই আছে সেগুলো ডুপ্লিকেট হবে না)
        mig = await db.settings.find_one({"id": "random_links_migrated"})
        if not mig:
            await db.settings.update_one({"id": "direct_links"}, {"$addToSet": {"links": {"$each": DEFAULT_DIRECT_LINKS}}}, upsert=True)
            await db.settings.update_one({"id": "adult_direct_links"}, {"$addToSet": {"links": {"$each": DEFAULT_ADULT_DIRECT_LINKS}}}, upsert=True)
            await db.settings.update_one({"id": "random_links_migrated"}, {"$set": {"done": True}}, upsert=True)
            print("🎲 Random ad system: new direct links added to pools (normal+adult).")
        defaults = {"ad_count": 1, "ad_wait": 10, "watch_wait": 5, "bcast_del_hours": 72, "banners_enabled": False,
                    # 🆕 মালিকের ১১শ রাউন্ড: প্রতি-কোয়ালিটি কয়েন ১০, বিজ্ঞাপন-কয়েন ৫×৩/দিন → ১২ ঘণ্টা কুলডাউন,
                    # ডাইরেক্ট-লিংক গেট চালু — সব অ্যাডমিন-প্যানেল থেকে বদলানো যায়
                    "coin_per_quality": 10, "adcoin_reward": 5, "adcoin_daily": 3, "adcoin_cooldown_h": 12,
                    "direct_ads_enabled": True,
                    # 🆕 মালিকের নতুন নির্দেশ: রিকোয়েস্ট-নোটিফিকেশন "খুলে দেখুন" → মুভি-কার্ড দেখানোর পর
                    # এই সেকেন্ড পরে নোটিফিকেশন + কার্ড দুটোই অটো-ডিলিট (প্যানেল থেকে বদলানো যায়)
                    "req_del_sec": 15}
        for key, val in defaults.items():
            cfg = await db.settings.find_one({"id": key})
            if not cfg:
                await db.settings.update_one({"id": key}, {"$set": {"value": val}}, upsert=True)
        # 📺 মনিটেক কনফিগ (নতুন DB-তে একবারই): মালিকের দেওয়া rewarded-interstitial কোড সিড —
        # এন্ট্রি দুই রকম: 'code' (Monetag SDK জোন — show_<zone>()) আর 'link' (মনিটেক ডাইরেক্ট লিঙ্ক)।
        # রোটেশনে র‍্যান্ডমলি ঘুরে ঘুরে চলে; অ্যাডমিন প্যানেল থেকে যত খুশি যোগ/মুছে ফেলা যায়।
        mt_cfg = await db.settings.find_one({"id": "monetag_ads"})
        if not mt_cfg:
            await db.settings.update_one({"id": "monetag_ads"}, {"$set": {
                "enabled": True,
                "entries": [{"type": "code", "value": "10919497", "added_at": datetime.datetime.utcnow()}]}}, upsert=True)
            print("📺 Seeded Monetag config (rewarded interstitial zone 10919497).")
    except Exception as e:
        print(f"Seed ads error: {e}")

# 📝 লগ চ্যানেল লোড: অ্যাডমিন /setlogchannel দিয়ে চ্যানেল বদলালে DB-তে সেভ হয়,
# বট রিস্টার্ট হলেও সেখান থেকে আবার লোড হয় (env এর LOG_CHANNEL_ID ডিফল্ট হিসেবে থাকে)
async def load_log_channel():
    global LOG_CHANNEL_ID
    try:
        cfg = await db.settings.find_one({"id": "log_channel"})
        if cfg and cfg.get("chat_id"):
            LOG_CHANNEL_ID = cfg["chat_id"]
            print(f"📝 Log channel loaded from DB: {LOG_CHANNEL_ID} ({cfg.get('title', '')})")
    except Exception as e:
        print(f"Log channel load error: {e}")

# ==========================================
# 4. Security & Authentication Methods
# ==========================================
def validate_tg_data(init_data: str) -> bool:
    try:
        parsed_data = dict(urllib.parse.parse_qsl(init_data))
        hash_val = parsed_data.pop('hash', None)
        auth_date = int(parsed_data.get('auth_date', 0))
        if not hash_val or time.time() - auth_date > 86400:
            return False
        data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(parsed_data.items()))
        secret_key = hmac.new(b"WebAppData", TOKEN.encode(), hashlib.sha256).digest()
        calculated_hash = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
        return calculated_hash == hash_val
    except:
        return False

def verify_admin(credentials: HTTPBasicCredentials = Depends(security)):
    correct_username = secrets.compare_digest(credentials.username, "admin")
    correct_password = secrets.compare_digest(credentials.password, ADMIN_PASS)
    if not (correct_username and correct_password):
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Incorrect", headers={"WWW-Authenticate": "Basic"})
    return True

# ==========================================
# 5. Background Tasks
# ==========================================
async def auto_delete_worker():
    while True:
        try:
            now = datetime.datetime.utcnow()
            async for msg in db.auto_delete.find({"delete_at": {"$lte": now}}):
                try:
                    await bot.delete_message(chat_id=msg["chat_id"], message_id=msg["message_id"])
                except:
                    pass
                await db.auto_delete.delete_one({"_id": msg["_id"]})
                await asyncio.sleep(0.5)
        except:
            pass
        await asyncio.sleep(60)

async def _track_auto_delete(chat_id: int, message_id: int, seconds: float):
    """⏳ একটা মেসেজ `seconds` পরে অটো-ডিলিটের রেকর্ড — auto_delete_worker সময় হলেই মুছে দেয়।
    (মালিকের ৮ম রাউন্ড: /start-এর মুভি-কার্ড ১০ সেকেন্ড, ইউজারের /start-বাবল ১ মিনিট — চ্যাট ক্লিন থাকবে)"""
    try:
        await db.auto_delete.insert_one({"chat_id": chat_id, "message_id": message_id,
                                         "delete_at": datetime.datetime.utcnow() + datetime.timedelta(seconds=seconds)})
    except Exception as _e:
        print(f"⚠️ auto-delete track error: {_e}")

async def auto_lock_worker():
    while True:
        try:
            # ২৪ ঘণ্টা আগের সময় বের করা হচ্ছে
            expire_time = datetime.datetime.utcnow() - datetime.timedelta(hours=24)
            
            # ডেটাবেস থেকে ২৪ ঘণ্টা আগে আনলক করা মুভিগুলো ডিলিট করা হচ্ছে
            result = await db.user_unlocks.delete_many({"unlocked_at": {"$lte": expire_time}})
            
            # কনসোলে লগ দেখানোর জন্য (প্রয়োজন না হলে রাখতে পারেন)
            if result.deleted_count > 0:
                print(f"🔒 Auto-locked {result.deleted_count} movies (24 hrs expired).")
        except Exception as e:
            print(f"Auto-lock worker error: {e}")
            
        # প্রতি ১ ঘণ্টা পর পর চেক করবে
        await asyncio.sleep(3600)

# নতুন কিউ ওয়ার্কার (ব্রডকাস্ট একটি একটি করে পাঠাবে)
async def broadcast_queue_worker():
    while True:
        try:
            # কিউ থেকে ডেটা নিবে (আগের ব্রডকাস্ট শেষ না হলে এখানে অপেক্ষা করবে)
            task_data = await broadcast_queue.get()
            await run_movie_broadcast(task_data['data'], task_data['selected_cats'], task_data['admin_id'], task_data.get('movie_id'))
            broadcast_queue.task_done()
        except Exception as e:
            print(f"Queue Worker Error: {e}")
            await asyncio.sleep(5)

async def broadcast_purge_worker():
    """🧹 মালিকের নতুন নির্দেশ (ব্রডকাস্ট-ম্যানেজার): ব্রডকাস্ট-রেকর্ড expires_at (created_at + bcast_del
    ঘণ্টা, ডিফল্ট ২৪) পার হলে অ্যাডমিন-প্যানেলের লিস্ট থেকেও অটো-ডিলিট হবে — ইউজারের চ্যাটের মেসেজ
    auto_delete_worker-ই মুছে দেয়, এখানে শুধু রেকর্ড পার্জ। bcast_del=0 (অফ) হলে expires_at নাই —
    রেকর্ড চিরতরে থাকবে (মালিক চাইলে প্যানেল থেকে ম্যানুয়ালি মুছবেন)।"""
    while True:
        try:
            now = datetime.datetime.utcnow()
            await db.broadcasts.delete_many({"expires_at": {"$ne": None, "$lte": now}})
        except Exception:
            pass
        await asyncio.sleep(600)  # ১০ মিনিট পরপর চেক

# স্টার্টআপ ইভেন্ট
@app.on_event("startup")
async def on_startup():
    # 🛡️ ক্র্যাশ-প্রুফ স্টার্টআপ: যেকোনো ধাপ ফেল করলেও বট + anti-sleep pinger চালু থাকবে
    # 👁 view-backfill: পুরনো পোস্টের ভিউ ডাউনলোড-ভিত্তিক ঠিক করে (নতুন আপলোড রিয়েল ভিউতেই থাকে)
    for _name, _coro in (("db-init", init_db()), ("admins", load_admins()), ("banned", load_banned_users()), ("ads-seed", seed_default_ads()), ("log-channel", load_log_channel()), ("view-backfill", backfill_movie_views())):
        try: await _coro
        except Exception as e: print(f"⚠️ Startup step '{_name}' failed — বট তবুও চলবে: {e}")
    # 🤖 বটের আসল ইউজারনেম নিজেই ধরে নিচ্ছি — BOT_USERNAME env ভুল/না দিলেও
    # চ্যানেল পোস্টের t.me ডিপ-লিংক (startapp) ঠিক থাকবে
    global BOT_USERNAME
    try:
        me = await bot.get_me()
        BOT_USERNAME = me.username
        print(f"🤖 Bot: @{BOT_USERNAME}")
    except Exception as e:
        print(f"get_me failed: {e}")
    # 🎯 মেনু-বাটনে ওয়েব অ্যাপ বসিয়ে দিচ্ছি → t.me/<bot>?startapp= ডিপ-লিংক সবসময় কাজ করবে
    # (লগ চ্যানেলের Watch Now এই লিংক দিয়েই মিনি অ্যাপ খোলে; BotFather-এ আলাদা কিছু সেট না করলেও চলবে)
    if APP_URL:
        try:
            await bot.set_chat_menu_button(menu_button=types.MenuButtonWebApp(text="🎬 Open App", web_app=types.WebAppInfo(url=APP_URL)))
        except Exception as e:
            print(f"Menu button set failed: {e}")
    asyncio.create_task(auto_delete_worker())
    asyncio.create_task(broadcast_queue_worker())
    asyncio.create_task(broadcast_purge_worker())  # 📢 ব্রডকাস্ট-রেকর্ড ২৪ ঘণ্টা পর auto-purge (মালিকের নতুন নির্দেশ)
    asyncio.create_task(auto_lock_worker())
    asyncio.create_task(schedule_worker())  # ⏰ শিডিউল-কিউ ওয়ার্কার (মালিকের নতুন শিডিউল-সিস্টেম)
    asyncio.create_task(self_pinger()) # ✅ এই লাইনটা যোগ করো
    # 🖼️ বট-প্রোফাইলের খালি "Description" লাইনে পরিষ্কার বর্ণনা বসাই (১ বার, স্টার্টআপে)
    # 📌 নোট: "X monthly users" ব্যাজটা টেলিগ্রাম নিজেই বটের আসল মান্থলি-অ্যাক্টিভ-ইউজার দেখে অটো দেখায় —
    #     কোড দিয়ে ওইটা সেট/সরানোর কোনো Bot API নেই; আসল ইউজার বাড়লে টেলিগ্রাম নিজেই নম্বর বাড়াবে।
    try:
        await bot.set_my_description("🎬 সিনেমা ও ওয়েব সিরিজের রাজ্য — নিচের Open App চাপুন অথবা START দিন, নতুন আপডেট সবার আগে এখানেই!")
        await bot.set_my_short_description("🎬 মুভি ও ওয়েব সিরিজ ফ্রি-তে দেখুন — Open App / START চাপুন!")
    except Exception as e:
        print(f"Description set failed: {e}")

# ==========================================
# 6. Telegram Bot Commands
# ==========================================
@dp.message(Command("start"))
async def start_cmd(message: types.Message, state: FSMContext):
    # 🛡️ /start বুলেট-প্রুফ: ভেতরের যেকোনো ধাপে ভুল হলেও ইউজার সবসময় উত্তর পাবে —
    # (আগে ভেতরের কোনো ডাটাবেজ-এররে /start পুরোপুরি চুপ হয়ে যেত — START ক্লিক করে কিছুই আসত না)
    try:
        await _start_flow(message, state)
    except Exception as _se:
        print(f"⚠️ Start flow error → fallback welcome যাচ্ছে: {_se}")
        try:
            _fb_kb = []
            if APP_URL: _fb_kb.append([types.InlineKeyboardButton(text="🎬 Watch Now", web_app=types.WebAppInfo(url=APP_URL))])
            # 🛡️ চ্যানেল-বাটন হার্ডকোডেড (DB ছাড়াই কাজ করে) — fallback হলেও বাটন সবসময় আসবে
            _fb_kb.append([types.InlineKeyboardButton(text="🚀 Join Channel", url="https://t.me/addlist/MwbWNafSFK4yZjhl"),
                           types.InlineKeyboardButton(text="🔴 18+ Channel", url="https://t.me/+W5V9-mn08jMyYTE1")])
            await message.answer(
                f"👋 <b>স্বাগতম {message.from_user.first_name}!</b>\n\n🎬 Movie Box জগতে আপনাকে স্বাগতম। নিচের বাটনে ক্লিক করে মুভি উপভোগ করুন।",
                parse_mode="HTML",
                reply_markup=types.InlineKeyboardMarkup(inline_keyboard=_fb_kb) if _fb_kb else None)
        except Exception:
            pass

async def _start_flow(message: types.Message, state: FSMContext):
    uid = message.from_user.id
    if uid in banned_cache:
        return await message.answer("🚫 আপনাকে ব্যান করা হয়েছে।", parse_mode="HTML")

    await state.clear()
    now = datetime.datetime.utcnow()
    args = message.text.split(" ")
    payload = args[1].strip() if len(args) > 1 else ""

    # 👥 মালিকের ১১শ রাউন্ড (স্ক্রিনশট-৬): shu_ = "বন্ধুকে শেয়ার করে ফ্রি আনলক" লিঙ্ক (?start=shu_<token>)।
    # নিয়ম: শুধু **নতুন** বন্ধুর জয়েনে আনলক হয় —
    # • বন্ধু নতুন (বটে নেই): রেজিস্ট্রেশন হবে → মুভি-পোস্টার-কার্ড (m_ ফ্লো) → বন্ধু ওয়াচ-নাও
    #   (মুভি-পেজ) খুললেই ইনভাইটারের সেই কোয়ালিটি আনলক + ইনভাইটারকে খবর। কেউ কোনো পয়েন্ট পাবে না।
    # • বন্ধু আগে থেকেই বটে আছে: আনলক হবে না — ইনভাইটারকে বার্তা যাবে
    #   "আপনি যে ফ্রেন্ডকে শেয়ার করছেন সে আগেই আমাদের সাথে সংযুক্ত আছে" (ঘণ্টায় একবার)।
    _shu_doc = None
    if payload.startswith("shu_") and len(payload) > 8:
        try:
            sdoc = await db.share_unlocks.find_one({"token": payload[4:], "created_at": {"$gte": now - datetime.timedelta(hours=48)}})
            if sdoc and sdoc.get("movie_id") and sdoc.get("inviter") and int(sdoc.get("inviter") or 0) != uid:
                _shu_doc = sdoc
                _shu_mid = str(sdoc["movie_id"])
                user_row = await db.users.find_one({"user_id": uid})
                if user_row:
                    # পুরনো ফ্রেন্ড — আনলক নেই, ইনভাইটারকে বার্তা (একই লিঙ্কে বারবার স্প্যাম নয়: ঘণ্টায় একবার)
                    last_n = sdoc.get("notified_at")
                    if not last_n or (now - last_n) > datetime.timedelta(hours=1):
                        await db.share_unlocks.update_one({"_id": sdoc["_id"]}, {"$set": {"notified_at": now}})
                        try:
                            await bot.send_message(int(sdoc["inviter"]),
                                "⚠️ <b>আনলক হয়নি!</b>\n\nআপনি যে বন্ধুকে শেয়ার করেছেন সে <b>আগেই আমাদের সাথে সংযুক্ত আছে</b>।\n"
                                "👥 শুধু <b>নতুন</b> বন্ধুর লিঙ্কেই কোয়ালিটি ফ্রি আনলক হয় — এমন বন্ধুকে লিঙ্কটা পাঠান যে আমাদের বটে এখনো জয়েন করেনি।",
                                parse_mode="HTML")
                        except Exception: pass
                payload = f"m_{_shu_mid}"  # পোস্টার-কার্ড ফ্লো: নতুন হলে কার্ড থাকবে, পুরনো হলে ৩০ সেকেন্ডে ডিলিট
        except Exception:
            _shu_doc = None

    # 🎯 নতুন ইউজার অটো-ডেলিভারি: ওয়েব অ্যাপে অ্যাড দেখা শেষ করে "বটে যান" চেপে এসে
    # START চাপলে পেন্ডিং ফাইলটি সাথে সাথে পাঠিয়ে দেওয়া হয় — ইউজার বটের মেম্বারও হয়ে যায়
    delivered = False
    if payload and ObjectId.is_valid(payload):
        pending = await db.pending_files.find_one({"user_id": uid, "movie_id": payload})
        if pending:
            m = await db.movies.find_one({"_id": ObjectId(payload)})
            if m:
                ok, _ = await deliver_movie_file(uid, m)
                if ok:
                    delivered = True
                    await db.movies.update_one({"_id": ObjectId(payload)}, {"$inc": {"clicks": 1}})
                    await db.user_unlocks.update_one({"user_id": uid, "movie_id": payload}, {"$set": {"unlocked_at": now}}, upsert=True)
                    # 🛡️ গেট-ফানেল: ওয়েব অ্যাপে ভেরিফাই হওয়া গেটগুলো এখানে খরচ হিসেবে ধরা হলো
                    try: await gate_consume(uid, payload)
                    except Exception: pass
                    await db.pending_files.delete_one({"_id": pending["_id"]})
            else:
                # মুভিটি আর DB-তে নেই → পেন্ডিং রেকর্ড মুছে ফেলা হলো
                await db.pending_files.delete_one({"_id": pending["_id"]})

    # 🎯 ওল্ড ইউজার f_ ডিপ-লিঙ্ক ডেলিভারি (?start=f_<movie_id>) — কম্প্যাটিবিলিটি ব্লক:
    # আগের ডিপ্লয়ে সেন্ডিং-ফ্লোর রিডাইরেক্ট এই f_ লিঙ্ক নিত; এখন অটো-সেন্ড ফ্লো পে-লোডহীন রিডাইরেক্ট নেয়
    # (কোনো /start কমান্ড দেখা যায় না), তবে পুরনো মেসেজে ছড়ানো f_ লিংক যেন এখনো কাজ করে সেজন্য ব্লকটা আছে।
    # পুরাতন ইউজার f_ লিঙ্কে এলে ফাইল নিজে থেকে ডেলিভারি হয়, কোনো টেক্সট যায় না (মালিকের নির্দেশ)।
    if payload.startswith("f_") and ObjectId.is_valid(payload[2:]):
        movie_id = payload[2:]
        m = await db.movies.find_one({"_id": ObjectId(movie_id)})
        if not m:
            payload = ""  # মুভি আর নেই → সাধারণ স্টার্ট
        else:
            user_row = await db.users.find_one({"user_id": uid})
            if user_row:
                # 🚫 মালিকের নির্দেশ: "এই তো আপনার ফাইল!" পয়েন্টার-মেসেজটা আর যাবেই না —
                # START চাপলেই বারবার/দুইবার একই লেখা এসে ইউজার বিরক্ত হত। ফাইল বট-চ্যাটেই
                # থাকে (ওপরে স্ক্রল করলেই মিলবে), তাই আলাদা কোনো লেখা পাঠানোর দরকারই নেই।
                recent = await db.user_unlocks.find_one({
                    "user_id": uid, "movie_id": movie_id,
                    "unlocked_at": {"$gte": now - datetime.timedelta(minutes=10)}})
                if not recent:
                    ok, _ = await deliver_movie_file(uid, m)
                    if ok:
                        await db.movies.update_one({"_id": ObjectId(movie_id)}, {"$inc": {"clicks": 1}})
                        await db.user_unlocks.update_one({"user_id": uid, "movie_id": movie_id}, {"$set": {"unlocked_at": now}}, upsert=True)
                        # ✅ ফাইল সদ্য ডেলিভারি হলো — ওয়েলকাম/কনফার্মেশন কিছুই পাঠানো হবে না (সাইলেন্ট)
                        delivered = True
                # ডেলিভারি ব্যর্থ/সদ্য-ডেলিভারি থাকলেও কোনো মেসেজ যাবে না — পুরাতন ইউজার সাইলেন্ট থাকবে
                payload = ""  # ফাইল নিজেই চ্যাটে আছে — Watch Now বাটন-ওভাররাইডের দরকার নেই
            else:
                # নতুন ইউজার f_ লিংকে এলে স্বাভাবিক রেজিস্ট্রেশন হবে; Watch Now বাটন ওই মুভির পেজ খুলবে
                payload = movie_id

    # 🎬 লগ-চ্যানেল ফ্লো (?start=m_<movie_id>) — মালিকের সংশোধিত নির্দেশ (রেফারেন্স বটের ভিডিও অনুযায়ী):
    # লগ-পোস্টের Watch Now চাপলে ইউজার বটে স্টার্ট হবে → **ফাইল নয়**, ওই মুভির **পোস্টার-কার্ড/মুভি-পোস্ট** আসবে
    # (🎬 নাম + 📦 মোট ফাইল + 👇 Watch Now বাটন) — কার্ডের Watch Now চাপলে সরাসরি মুভির পোস্টার/ডাউনলোড পেজ
    # (মিনি-অ্যাপ) খুলবে। কার্ডটা চ্যাটে থেকে যায় (রেফারেন্সের মতো)। ব্রডকাস্ট-পোস্ট অপরিবর্তিত (সরাসরি মিনি-অ্যাপ)।
    if payload.startswith("m_") and ObjectId.is_valid(payload[2:]):
        movie_id = payload[2:]
        mdoc = await db.movies.find_one({"_id": ObjectId(movie_id)})
        if not mdoc:
            payload = ""  # মুভি আর DB-তে নেই → সাধারণ স্টার্ট
        else:
            try:
                docs = await db.movies.find({"title": mdoc["title"]}).to_list(500)
                _quals = [str(d.get("quality") or "HD") for d in docs if d.get("quality")]
                card_text = (
                    f"🎬 <b>{mdoc['title']}</b>\n"
                    f"📦 মোট ফাইল: {len(docs)}\n"
                    + (f"🎯 কোয়ালিটি/এপিসোড: {', '.join(dict.fromkeys(_quals))}\n\n" if _quals else "\n")
                    + f"👇 নিচের <b>Watch Now</b> বাটনে ক্লিক করে ভিডিওটি দেখুন:"
                )
                card_kb = []
                if APP_URL:
                    card_kb.append([types.InlineKeyboardButton(text="🟢 Watch Now", web_app=types.WebAppInfo(url=f"{APP_URL}?open={movie_id}"))])
                else:
                    card_kb.append([types.InlineKeyboardButton(text="🟢 Watch Now", url=f"https://t.me/{BOT_USERNAME}?startapp={movie_id}")])
                # 📢 মেইন চ্যানেল — মালিকের নির্দেশ: "আমাদের মেইন চ্যানেলের লিঙ্ক সব জায়গায় হবে"
                card_kb.append([types.InlineKeyboardButton(text="🚀 Join Channel", url=MAIN_CHANNEL_URL)])
                card_markup = types.InlineKeyboardMarkup(inline_keyboard=card_kb)
                if mdoc.get("photo_id"):
                    _sent_card = await bot.send_photo(uid, photo=mdoc["photo_id"], caption=card_text, parse_mode="HTML", reply_markup=card_markup)
                else:
                    _sent_card = await bot.send_message(uid, card_text, parse_mode="HTML", reply_markup=card_markup, disable_web_page_preview=True)
                # ⏳ মালিকের ১০ম রাউন্ড (স্ক্রিনশট-১/২): নতুন-ইউজার আর পুরনো-ইউজারের নিয়ম আলাদা —
                # • নতুন (বট কোনোদিন START করেনি): /start-বাবল **থাকবে** — দুটোই ডিলিট হলে বট গায়েব
                #   হয়ে যায়, বট-লিস্টে দেখে না (মালিকের রিপোর্ট); শুধু মুভি-কার্ড ৩০ সেকেন্ডে ডিলিট
                # • পুরনো (started_once — স্টার্ট একবারই কাউন্ট, দুইবার না): /start-বাবল + কার্ড
                #   **দুটোই ৩০ সেকেন্ডে** অটো-ডিলিট (মালিকের নির্দেশ: "৩০ সেকেন্ডের জন্য রেখে দাও")
                # 🆕 মালিকের নতুন নির্দেশ: এই পোস্টার-কার্ডের ডিলিট-টাইমার এখন **অ্যাডমিন প্যানেল থেকে কন্ট্রোলযোগ্য** —
                # "start_card_del" সেটিং (৫ সেকেন্ড – ১০ মিনিট; ডিফল্ট ৩০ সেকেন্ড = আগের আচরণ অক্ষত)
                _card_sec = 30
                try: _card_sec = int(await get_setting("start_card_del", 30))
                except Exception: _card_sec = 30
                _card_sec = max(5, min(600, _card_sec))
                _u_first = await db.users.find_one({"user_id": uid}, {"started_once": 1})
                _is_first_start = not (_u_first and _u_first.get("started_once"))
                if getattr(_sent_card, "message_id", None):
                    await _track_auto_delete(uid, _sent_card.message_id, seconds=_card_sec)
                if getattr(message, "message_id", None) and not _is_first_start:
                    await _track_auto_delete(uid, message.message_id, seconds=_card_sec)
                delivered = True  # কার্ড-ই উত্তর — ওয়েলকাম-টেক্সট যাবে না (সাইলেন্ট স্টার্ট)
                await db.movies.update_one({"_id": ObjectId(movie_id)}, {"$inc": {"clicks": 1}})
            except Exception as _ce:
                print(f"⚠️ log-channel card error ({mdoc.get('title')}): {_ce}")

    user = await db.users.find_one({"user_id": uid})

    _ref_join_bonus = NEW_USER_BASE_COINS  # 💰 প্রত্যেক নতুন ইউজার বেস ৫ কয়েন নিয়ে শুরু ("০ কয়েন একদম কথাই নাই");
    # রেফার-লিঙ্কে জয়েন করলে নিচে +১৫ ওয়েলকাম-বোনাসে বদলে যায়
    if not user:
        if len(args) > 1 and args[1].startswith("ref_"):
            try:
                referrer_id = int(args[1].split("_")[1])
                if referrer_id != uid:
                    # 💰 মালিকের ৮ম রাউন্ড: প্রতি রেফারে রেফারার +১৫ কয়েন, নতুন ইউজারও +১৫ কয়েন
                    # (দুজনেই সমান লাভ; আগের "৫ রেফার → ২৪ ঘণ্টা VIP" নিয়ম সরানো)
                    await db.users.update_one({"user_id": referrer_id}, {"$inc": {"refer_count": 1, "coins": REFER_REWARD_COINS}})
                    # 🛠 ম্যানেজমেন্ট-রেকর্ড (মালিকের নতুন ট্যাব): কে কাকে ইনভাইট করলো + কত পয়েন্ট পেলো
                    await stat_event("refer_join", referrer_id,
                                     detail=f"👥 {(message.from_user.first_name or 'একজন বন্ধু')} রেফার-লিঙ্কে জয়েন করেছে", coins=REFER_REWARD_COINS)
                    # 🎯 মালিকের ৯ম রাউন্ড (স্ক্রিনশট-৪): ফ্রি-VIP প্রোগ্রাম — প্রতি ৩ রেফার সম্পন্নে
                    # অটোমেটিক ১ দিনের ফ্রি VIP (রেফারেন্স অ্যাপের মতো আইডিয়া, আমাদের স্টাইলে)
                    _ru = await db.users.find_one({"user_id": referrer_id}, {"refer_count": 1, "vip_until": 1})
                    _rc = (_ru or {}).get("refer_count", 0)
                    if _rc > 0 and _rc % 3 == 0:
                        _vip_now = datetime.datetime.utcnow()
                        _vip_base = _ru.get("vip_until") if (_ru or {}).get("vip_until") and _ru.get("vip_until") > _vip_now else _vip_now
                        await db.users.update_one({"user_id": referrer_id}, {"$set": {"vip_until": _vip_base + datetime.timedelta(days=1), "vip_plan": "1"}})
                        try:
                            await bot.send_message(referrer_id, f"🎯 <b>ফ্রি VIP আনলক!</b>\n👥 আপনার <b>{_rc} জন</b> রেফার সম্পন্ন — <b>১ দিনের ফ্রি VIP</b> অ্যাকাউন্টে যোগ হয়েছে! (১০০% অ্যাড-ফ্রি)\n🔥 আরও ৩ জন রেফার করলেই আবার ১ দিন ফ্রি VIP পাবেন!", parse_mode="HTML")
                        except: pass
                    _ref_name = message.from_user.first_name or "একজন বন্ধু"
                    try:
                        await bot.send_message(referrer_id, f"👥 <b>{_ref_name}</b> আপনার রেফার-লিঙ্ক দিয়ে জয়েন করেছে!\n🪙 <b>+{REFER_REWARD_COINS} কয়েন</b> আপনার ব্যালেন্সে যোগ হয়েছে!\n🎁 মিনি-অ্যাপ খুলে হেডারের কয়েন-বাটনে ব্যালেন্স দেখুন।", parse_mode="HTML")
                    except: pass
                    _ref_join_bonus = REFER_JOIN_BONUS
            except: pass
        # 🏁 মালিকের ১০ম রাউন্ড: started_once — প্রথম স্টার্টে মার্ক; এরপর থেকে সব স্টার্ট "পুরনো" (একবারই কাউন্ট)
        # 🆕 ১৪শ রাউন্ড (স্ক্রিনশট-৯): ফুল-নেম (first+last) আর @username সেভ — অ্যাডমিন টপ-ভিউয়ারে
        # আসল-নাম + ইউজারনেম দেখাবে (username না থাকলে Unknown)
        _fname = str(message.from_user.first_name or "").strip()
        _lname = str(getattr(message.from_user, "last_name", "") or "").strip()
        _uname = str(getattr(message.from_user, "username", "") or "").strip().lstrip("@")
        await db.users.insert_one({"user_id": uid, "first_name": (_fname + (" " + _lname if _lname else "")).strip() or "User", "username": _uname, "joined_at": now, "refer_count": 0, "coins": _ref_join_bonus, "last_checkin": now - datetime.timedelta(days=2), "vip_until": now - datetime.timedelta(days=1), "started_once": True})
    else:
        # 🆕 ১৪শ রাউন্ড: পুরনো ইউজারের নামও ফুল-নেমে আপডেট + @username সেভ/আপডেট
        _fname = str(message.from_user.first_name or "").strip()
        _lname = str(getattr(message.from_user, "last_name", "") or "").strip()
        _uname = str(getattr(message.from_user, "username", "") or "").strip().lstrip("@")
        await db.users.update_one({"user_id": uid}, {"$set": {"first_name": (_fname + (" " + _lname if _lname else "")).strip() or "User", "username": _uname, "started_once": True}})
        # 🛑 মালিকের নতুন রিপোর্ট ফিক্স: "/start কমান্ড কাজ করতেছে না" — আগের নিয়মে পুরাতন ইউজার
        # /start দিলে বট একদম চুপ থাকত (return), ফলে ওয়েলকাম-মেনু/বাটন কখনোই আসত না।
        # এখন পুরাতন ইউজারও /start দিলে নরমাল ওয়েলকাম-মেনু পাবে — /start সবসময় উত্তর দেয়।
        # (ফাইল-অটো-ডেলিভারির সাইলেন্ট-মোড আগের ব্লকেই ধরা আছে — সেক্ষেত্রে ফাইলই উত্তর)
        pass

    # 👥 শেয়ার-আনলক: নতুন ফ্রেন্ডের রেজিস্ট্রেশন শেষ → share_unlocks ডকে মার্ক (invited)।
    # এরপর বন্ধু ওই মুভি-পেজ খুললেই (claim) ইনভাইটারের কোয়ালিটি আনলক + ইনভাইটারকে খবর যাবে।
    if _shu_doc:
        try:
            await db.share_unlocks.update_one(
                {"_id": _shu_doc["_id"], "inviter": {"$ne": uid}},
                {"$set": {"invited": uid, "invited_at": datetime.datetime.utcnow()}})
        except Exception: pass

    # 📡 মালিকের নতুন অটো-সেন্ড ফ্লো: ওয়েব অ্যাপে ১০ সেকেন্ডের অ্যাড শেষ হয়ে ইউজার ফিরতেই
    # "Sending File..." দেখিয়ে ফাইল /api/send দিয়ে ডেলিভারি হয়ে যায়, তারপর পে-লোডহীন রিডাইরেক্টে
    # ইউজার সরাসরি বট-চ্যাটে চলে যায় + মিনি অ্যাপ ক্লোজ (কোনো /start কমান্ড দেখা যায় না)।
    # নতুন ইউজারের ক্ষেত্রে "বটে যান" মোডালের (?start=<movie_id>) START-এ পেন্ডিং ফাইল উপরের
    # ব্লকেই ডেলিভারি হয়ে যায় — সেক্ষেত্রেও এখানে বট একদম চুপ থাকবে, কোনো লেখা যাবে না।
    if delivered:
        return

    tg_cfg = await db.settings.find_one({"id": "tg_link"})
    tg_link = tg_cfg.get("url", "https://t.me/addlist/MwbWNafSFK4yZjhl") if tg_cfg else "https://t.me/addlist/MwbWNafSFK4yZjhl"
    link_18 = "https://t.me/+W5V9-mn08jMyYTE1"

    # 🛡️ /start বাটন বুলেট-প্রুফ: APP_URL (Render এনভ) মিস হলেও চ্যানেল-বাটনগুলো সবসময় আসবে —
    # (আগে Watch Now আনকন্ডিশনাল ছিল → APP_URL মিস থাকলে পুরো বাটন-বিল্ড ক্র্যাশ → বাটনহীন মেসেজ যেত)
    kb = []
    if APP_URL:
        kb.append([types.InlineKeyboardButton(text="🎬 Watch Now", web_app=types.WebAppInfo(url=APP_URL))])
    # 👥 মালিকের ৯ম রাউন্ড (স্ক্রিনশট-৩): Watch Now-এর ঠিক নিচে রেফার-বাটন — চাপলেই রেফার-প্যানেল
    # (রেফার-লিঙ্ক + "আপনি +১৫, বন্ধুও +১৫" + মোট রেফার-সংখ্যা)
    kb.append([types.InlineKeyboardButton(text="👥 বন্ধুদের রেফার করুন — কয়েন জিতুন", callback_data="my_refer")])
    kb.append([types.InlineKeyboardButton(text="🚀 Join Channel", url=tg_link), types.InlineKeyboardButton(text="🔴 18+ Channel", url=link_18)])

    # 🔗 ডিপ-লিংক (?start=<movie_id>) দিয়ে এসেছে কিন্তু পেন্ডিং ডেলিভারি হয়নি →
    # Watch Now বাটন সরাসরি ওই মুভির ডাউনলোড পেজ খুলবে (অ্যাড ফ্লো অপরিবর্তিত থাকবে)
    if payload and ObjectId.is_valid(payload) and not delivered and APP_URL:
        kb[0] = [types.InlineKeyboardButton(text="🎬 Watch Now", web_app=types.WebAppInfo(url=f"{APP_URL}?open={payload}"))]

    markup = types.InlineKeyboardMarkup(inline_keyboard=kb)

    text = f"👋 <b>স্বাগতম {message.from_user.first_name}!</b>\n\n🎬 Movie Box জগতে আপনাকে স্বাগতম। নিচের বাটনে ক্লিক করে মুভি উপভোগ করুন।\n\n🔍 <b>টিপস:</b> যেকোনো মুভি খুঁজতে শুধু মুভির নামটা লিখে পাঠান — পোস্টারসহ খুঁজে দেখাবো! (নামের একটা অংশ দিলেও চলবে)"
    if delivered:
        text = "✅ <b>আপনার ফাইল সফলভাবে ডেলিভারি হয়েছে — উপরে চেক করুন! 🎉</b>\n\n" + text
    if uid in admin_cache: text += "\n\n⚙️ <b>অ্যাডমিন মোড অন.</b>"
    _sent_welcome = await message.answer(text, reply_markup=markup, parse_mode="HTML")
    # 🆕 মালিকের ১৩শ রাউন্ড (স্ক্রিনশট-৬): ওল্ড ইউজার (আগে একবার START দিয়েছে) আবার /start দিলে
    # এই ওয়েলকাম-কার্ডটা **১০ সেকেন্ডেই অটো-ডিলিট** — মুভি-পোস্টারের সাথে চ্যাট পরিষ্কার থাকবে।
    # নতুন ইউজারের ওয়েলকাম থাকবে (প্রথমবার সব পড়বে)।
    if user:
        try: await _track_auto_delete(uid, _sent_welcome.message_id, seconds=10)
        except Exception: pass

# ==========================================
# 👥 রেফার-প্যানেল (মালিকের ৯ম রাউন্ড, স্ক্রিনশট-৩): ওয়েলকামের "রেফার করুন" বাটন + /refer কমান্ড —
# রেফার-লিঙ্ক + "আপনি +১৫, বন্ধুও +১৫" + মোট রেফার-সংখ্যা + ফ্রি-VIP প্রগ্রেস একসাথে
# ==========================================
async def _send_refer_panel(chat_id: int, uid: int):
    try:
        u = await db.users.find_one({"user_id": uid}) or {}
        rc = int(u.get("refer_count", 0) or 0)
        prog = rc % 3
        link = f"https://t.me/{BOT_USERNAME}?start=ref_{uid}"
        _share_txt = urllib.parse.quote(f"🎬 Movie Box-এ সব মুভি ফ্রি! আমার লিঙ্ক দিয়ে জয়েন করলে আমরা দুজনেই +{REFER_JOIN_BONUS} কয়েন পাবো!", safe="")
        _share_url = urllib.parse.quote(link, safe="")
        text = (f"👥 <b>রেফার করে কয়েন জিতুন!</b>\n\n"
                f"🔗 <b>আপনার রেফার-লিঙ্ক:</b>\n{link}\n\n"
                f"💰 লিঙ্কে বন্ধু জয়েন করলে — <b>আপনি +{REFER_REWARD_COINS} কয়েন</b>, আপনার বন্ধুও <b>+{REFER_JOIN_BONUS} কয়েন</b> পাবে!\n"
                f"📊 আপনার মোট রেফার: <b>{rc} জন</b>\n"
                f"🎯 এই রাউন্ডের প্রগ্রেস: <b>{prog}/3</b> — প্রতি ৩ রেফারে <b>১ দিনের ফ্রি VIP</b>!\n\n"
                f"👇 নিচের Share বাটনে এক ক্লিকে লিঙ্কটা বন্ধুদের কাছে পাঠান!")
        kb = [[types.InlineKeyboardButton(text="🚀 বন্ধুদের কাছে পাঠান", url=f"https://t.me/share/url?url={_share_url}&text={_share_txt}")]]
        await bot.send_message(chat_id, text, parse_mode="HTML", reply_markup=types.InlineKeyboardMarkup(inline_keyboard=kb), disable_web_page_preview=True)
    except Exception as e:
        print(f"⚠️ refer panel error: {e}")

@dp.message(Command("refer", "ref"))
async def refer_cmd(m: types.Message):
    await _send_refer_panel(m.chat.id, m.from_user.id)

@dp.callback_query(F.data == "my_refer")
async def my_refer_cb(c: types.CallbackQuery):
    try: await c.answer()
    except: pass
    await _send_refer_panel(c.message.chat.id, c.from_user.id)

@dp.message(Command("stats"))
async def bot_stats(m: types.Message):
    if m.from_user.id not in admin_cache: return
    total_users = await db.users.count_documents({})
    total_movies = await db.movies.count_documents({})
    vip_users = await db.users.count_documents({"vip_until": {"$gt": datetime.datetime.utcnow()}})
    text = f"📊 <b>Bot Statistics</b>\n\n👥 Total Users: <b>{total_users}</b>\n💎 VIP Users: <b>{vip_users}</b>\n🎬 Total Movies: <b>{total_movies}</b>"
    await m.answer(text, parse_mode="HTML")

@dp.message(Command("ban"))
async def ban_user(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        uid = int(m.text.split()[1])
        await db.banned.update_one({"user_id": uid}, {"$set": {"user_id": uid}}, upsert=True)
        banned_cache.add(uid)
        await m.answer(f"🚫 User <code>{uid}</code> ব্যান করা হয়েছে।", parse_mode="HTML")
    except: await m.answer("⚠️ /ban USER_ID", parse_mode="HTML")

@dp.message(Command("unban"))
async def unban_user(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        uid = int(m.text.split()[1])
        await db.banned.delete_one({"user_id": uid})
        banned_cache.discard(uid)
        await m.answer(f"✅ User <code>{uid}</code> আনব্যান করা হয়েছে।", parse_mode="HTML")
    except: await m.answer("⚠️ /unban USER_ID", parse_mode="HTML")

# ==========================================
# 🔍 ইউজারের মেসেজ = মুভি সার্চ: নামের যেকোনো অংশ (একটা অক্ষর হলেও) দিলেই
# পোস্টারসহ সুন্দর রেজাল্ট + Watch on Home বাটন। না পেলে সুন্দর গাইড মেসেজ +
# রিকোয়েস্ট অ্যাডমিনের কাছে চলে যাবে — অ্যাডমিন ✍️ রিপ্লাই চাপলে সরাসরি ইউজারকে উত্তর যাবে।
# ==========================================
async def search_movies_smart(q: str, limit: int = 6, enforce_digits: bool = True):
    """🔍 স্মার্ট মুভি সার্চ — নামের যেকোনো অংশ দিয়ে খোঁজা যায়।
    ধাপ ১: সব শব্দ টাইটেলে মিলতে হবে (AND — 'রঘু ডাকাত' দিলে 'রঘু ডাকাত' পাবে);
    ধাপ ২: না পেলে যেকোনো একটা শব্দ মিললেই (OR — ভুল/আংশিক নামে কাছাকাছি সাজেশন)।
    এক্স্যাক্ট ম্যাচ সবার আগে, তারপর বেশি ভিউ পাওয়া মুভি আগে।"""
    q = (q or "").strip()
    if not q or len(q) > 60: return []
    # 🔢 কোয়ারির সব সংখ্যা ('KGF2'→2, 'Kgf 2'→2, '2026'→2026) — শেষে ফলাফল-ফিল্টারে ব্যবহৃত হয়
    q_digits = sorted({int(x) for x in re.findall(r"(?<!\d)(\d{1,4})(?!\d)", q.lower())})
    words = [w for w in re.split(r"\s+", q.lower()) if w]
    if not words: return []
    async def run_pipeline(match_stage):
        # 🔞 বট-সার্চেও অ্যাডাল্ট বাদ — নরমাল নাম লিখলে অ্যাডাল্ট মুভি আর ভেসে উঠবে না (মালিকের রিপোর্ট ফিক্স)
        stage = dict(match_stage)
        stage["$nor"] = ADULT_MATCH_OR
        pipeline = [
            {"$match": stage},
            {"$group": {"_id": "$title", "doc_id": {"$first": {"$toString": "$_id"}}, "photo_id": {"$first": "$photo_id"}, "quality": {"$first": "$quality"}, "year": {"$first": "$year"}, "clicks": {"$sum": "$clicks"}, "views": {"$sum": "$views"}, "created_at": {"$max": "$created_at"}, "parts": {"$sum": 1}, "qualities": {"$addToSet": {"$ifNull": ["$quality", "HD"]}}}},
            {"$sort": {"created_at": -1}},
            {"$limit": 40},
        ]
        try: return await db.movies.aggregate(pipeline).to_list(40)
        except Exception: return []
    results = await run_pipeline({"$and": [{"title": {"$regex": _title_regex(w), "$options": "i"}} for w in words]})
    # OR-ধাপ শুধু অক্ষর-শব্দে — সংখ্যা ('kgf 2'-এর '2') একা মিলে অন্য কোনো মুভি টেনে আনতে পারে না
    words_alpha = [w for w in words if not w.isdigit()]
    if not results and len(words_alpha) > 1:
        results = await run_pipeline({"$or": [{"title": {"$regex": _title_regex(w), "$options": "i"}} for w in words_alpha]})
    if not results:
        # 🩹 ধাপ ৩: বানান-ভুল ফাজি-ম্যাচ — ৪+ অক্ষরের শব্দ সাম্প্রতিক টাইটেলের শব্দের কাছে হলে সেই ভিত্তি-নামে আবার খোঁজা
        fuzzy = await _fuzzy_pick(words)
        if fuzzy:
            results = await run_pipeline({"$and": [{"title": {"$regex": re.escape(w), "$options": "i"}} for w in fuzzy.split()]})
    if not results:
        # 🌐 ধাপ ৪: ব্যঞ্জন-কঙ্কাল ফলব্যাক (বাংলা↔ল্যাটিন + বানান-ভুল) — 'ব্যাচেলর পয়েন্ট'/'রঘু ডাকাত' ক্রস-স্ক্রিপ্ট ম্যাচ;
        # গ্রুপ ও বট একই ফাংশন ব্যবহার করে বলে দুটোতেই একই রকম রেসপন্স
        try:
            cand_rows = await db.movies.aggregate([{"$sort": {"created_at": -1}}, {"$limit": 500}, {"$project": {"title": 1, "_id": 0}}]).to_list(500)
        except Exception: cand_rows = []
        cand_titles = []
        for r in cand_rows:
            t = r.get("title") or (r.get("_id") if isinstance(r.get("_id"), str) else "") or ""
            if t: cand_titles.append(t)
        hit2 = _skeleton_hit(words, cand_titles) if cand_titles else None
        if hit2:
            base2 = _base_name_of(hit2)
            results = await run_pipeline({"$and": [{"title": {"$regex": _title_regex(w), "$options": "i"}} for w in base2.split()]})
    # 🔢 সংখ্যা-কোয়ারির ফিল্টার: 'KGF2'-এর '2' ফলাফলে না-থাকলে ওই নাম-মিল ভুয়া (সিকুয়েল/পর্বটা ডাটাবেসে নেই) —
    # খালি ফেরত = বট ও গ্রুপ দুটোতেই মিস-রিপ্লাই যাবে, ভুল মুভি দেখাবে না; মিস-সিমিলার খোঁজায় এই ফিল্টার বন্ধ থাকে
    if results and q_digits and enforce_digits:
        results = [mm for mm in results if all(_doc_has_ep(mm, d) for d in q_digits)]
    if not results: return []
    ql = q.lower()
    def rank(mm):
        t = (mm["_id"] or "").lower()
        if t == ql: return 0
        if t.startswith(ql): return 1
        if ql in t: return 2
        return 3
    # 🆕 লেটেস্ট আগে: টাইটেল/কোয়ালিটি থেকে সর্বোচ্চ পর্ব-নম্বর বের করে নতুন আপলোড আগে দেখানো হয়,
    # তারপর বেশি ভিউ — ফলে 'Becholor Point' লিখলে নতুন চ্যাপ্টার (যেমন EP 129-134) সবার আগে আসে
    results.sort(key=lambda mm: (rank(mm), -_doc_latest_ep(mm["_id"], mm.get("qualities")), -(mm.get("clicks") or 0)))
    out = []
    for mm in results[:limit]:
        out.append({"title": mm["_id"], "doc_id": mm.get("doc_id"), "photo_id": mm.get("photo_id"), "quality": mm.get("quality"), "year": mm.get("year"), "parts": mm.get("parts", 1), "clicks": mm.get("clicks", 0), "qualities": _qualities_desc(mm.get("qualities"))})
    return out

def _title_regex(w):
    """ছোট ASCII-টোকেন (≤৩ অক্ষর) শব্দ-সীমায় (\b) মিলবে — 'rr'/'rrr' টুকরা-টোকেন র‍্যান্ডম টাইটেলের ভেতরে
    ('horror'-এর 'rr') ঢুকে ভুয়া-ম্যাচ বানাতে পারে না; বাংলা/বড় টোকেন আংশিক-ম্যাচের জন্য সাবস্ট্রিং"""
    if len(w) <= 3 and w.isascii() and any(c.isalnum() for c in w):
        return rf"\b{re.escape(w)}\b"
    return re.escape(w)

def _tok_in_title(w, t):
    """ok-চেকের টোকেন-ম্যাচ — ছোট ASCII-টোকেন শব্দ-সীমায়, বাকি সাবস্ট্রিং"""
    if len(w) <= 3 and w.isascii() and any(c.isalnum() for c in w):
        return re.search(rf"\b{re.escape(w)}\b", t) is not None
    return w in t

def _base_name_of(title):
    """টাইটেল থেকে ভিত্তি-নাম: EP/AP/রেঞ্জ, সাল, S01-জাতীয় টোকেন কেটে
    ('Bachelor Point S05 (2026) EP 129-134' → 'Bachelor Point') — লিস্ট-সার্চের জন্য"""
    t = title or ""
    t = re.sub(r"\(\s*\d{4}\s*\)", " ", t)
    t = re.sub(r"(?i)\b(?:ep|eps|episode|ap|bp|part|pt)\s*[._-]*\s*\d{1,3}(?:\s*[-–]\s*\d{1,3})?", " ", t)
    t = re.sub(r"(?i)\b(?:season|s)\s*[._-]*\s*\d{1,2}\b", " ", t)
    t = re.sub(r"(?<!\d)\d{1,3}(?:\s*[-–]\s*\d{1,3})?(?!\d)", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" -:–")
    return t or (title or "")

async def _fuzzy_pick(words, limit_titles=500):
    """🩹 বানান-ভুল ফাজি-ম্যাচ: ৪+ অক্ষরের শব্দগুলো সাম্প্রতিক টাইটেলের শব্দের সাথে difflib-অনুপাতে
    মিলিয়ে সবচেয়ে কাছের টাইটেলের ভিত্তি-নাম ফেরত (না মিললে None)। সংখ্যা/ছোট-শব্দ এড়িয়ে যায় —
    তাই 'rrr'/'Haa'-জাতীয় জাঙ্কে ফাজি-ম্যাচ হয় না।"""
    import difflib
    qw = [w for w in (words or []) if len(w) >= 4 and not w.isdigit() and any(c.isalpha() for c in w)]
    if not qw: return None
    try:
        rows = await db.movies.aggregate([{"$sort": {"created_at": -1}}, {"$limit": limit_titles}, {"$project": {"title": 1, "_id": 0}}]).to_list(limit_titles)
    except Exception: return None
    titles = []
    for r in rows:
        t = r.get("title") or (r.get("_id") if isinstance(r.get("_id"), str) else "") or ""
        if t: titles.append(t)
    best_t, best_avg, best_max = None, 0.0, 0.0
    for t in titles:
        twords = _title_words(t)
        if not twords: continue
        ratios = []
        for w in qw:
            r = max((difflib.SequenceMatcher(None, w, tw).ratio() for tw in twords if abs(len(tw) - len(w)) <= 4), default=0.0)
            ratios.append(r)
        avg = sum(ratios) / len(ratios)
        mx = max(ratios)
        if mx >= 0.8 and avg >= 0.72 and (avg > best_avg or (avg == best_avg and mx > best_max)):
            best_t, best_avg, best_max = t, avg, mx
    return _base_name_of(best_t) if best_t else None

# ==========================================
# 🔢 সার্চ হেল্পার + রেন্ডারার: এপিসোড নম্বর ধরা ('AP30'/'ep 30'/'নাম 30'), কোয়ালিটি লিস্ট
# গুছানো (নতুন→পুরনো), রেজাল্ট ক্যাপশন + বাটন (মুভির নাম / NEXT / সিমিলার) এক জায়গা থেকে
# বানানো — ইউজার ও অ্যাডমিন সার্চ দুটোই একই রেন্ডারার ব্যবহার করে।
# ==========================================
def _tok_number(tok):
    mm = re.search(r"(?<!\d)(\d{1,4})(?!\d)", tok or "")
    return int(mm.group()) if mm else None

def _qualities_desc(quals):
    """নতুন→পুরনো ক্রমে গুছানো (EP 96 • EP 95 • ...); সংখ্যা না থাকলে আলফাবেটিক। সর্বোচ্চ ১২টা।"""
    def key(tok):
        n = _tok_number(tok)
        return (0, -n, "") if n is not None else (1, 0, tok or "")
    return sorted([t for t in (quals or []) if t], key=key)[:12]

def _doc_latest_ep(title, quals=()):
    """ডকুমেন্টের সর্বোচ্চ পর্ব-নম্বর (টাইটেল 'EP 129-134' হলে 134)।
    বছর '2026' বা রেজোলিউশন '1080p' পর্ব হিসেবে ধরা যাবে না — শুধু EP/AP-ধাঁচের টোকেন।"""
    nums = [int(x) for x in re.findall(r"(?<!\d)\d{1,3}(?!\d)", title or "")]
    for tok in (quals or []):
        if re.search(r"(?i)(?:\bep|\bap|episode)", tok or ""):
            n = _tok_number(tok)
            if n: nums.append(n)
    return max(nums) if nums else 0

def _is_series_quals(quals):
    """কোয়ালিটি টোকেনগুলো পর্ব-ধাঁচের (EP/AP) কিনা — হলে ক্যাপশনে 'Episodes', নাহলে 'Quality'"""
    return any(re.search(r"(?i)(?:\bep|\bap|episode)", t or "") for t in (quals or []))

def _short_title(t, n=64):
    """বাটনে টাইটেল — নাম আগে; লম্বা হলেও শুরুর নাম অক্ষত রেখে শেষে কাটা হয়"""
    t = t or ""
    return t if len(t) <= n else t[:n - 1].rstrip() + "…"

def _query_ep(q):
    """সার্চ টেক্সটে এপিসোড নম্বর খোঁজা — 'AP30', 'AP 30', 'ep 30', 'batchelor point 30' সব ধরবে"""
    mm = re.search(r"\b(?:ep|eps|episode|ap|bp|part|pt)\s*[._-]*\s*(\d{1,3})", q.lower())
    if mm: return int(mm.group(1))
    mm = re.search(r"(?<!\d)(\d{1,3})(?!\d)", q.lower())
    return int(mm.group(1)) if mm else None

def _doc_has_ep(mm, n):
    """ওই ডকুমেন্টে n নম্বর পর্ব আছে কিনা — টাইটেলে সরাসরি/রেঞ্জে ('EP 27-34' → 27≤30≤34), বা কোয়ালিটি লিস্টে"""
    t = mm.get("_id") or mm.get("title") or ""
    if re.search(rf"(?<!\d){n}(?!\d)", t): return True
    for a, b in re.findall(r"(\d{1,3})\s*[-–]\s*(\d{1,3})", t):
        if int(a) <= n <= int(b): return True
    for tok in (mm.get("qualities") or []):
        if _tok_number(tok) == n: return True
    # 'Bachelor Point S05'-জাতীয় টোকেনের নম্বর ('S05'→5) টাইটেল-শব্দ থেকেও মেলে
    for tw in _title_words(t):
        if _tok_number(tw) == n: return True
    return False

def build_search_reply(results, q, name=None, in_group=True):
    """🔍 সার্চ রেজাল্ট রেন্ডারার — লেটেস্ট আগে; 'AP30' লিখলে ৩০ নম্বর পর্বের ডকুমেন্ট টপে;
    নিচে সিমিলার বাটন (চাপলেই ওই পর্ব/মুভির পেজে সরাসরি ঢোকে)। Returns (caption, markup, best)"""
    q_num = _query_ep(q)
    best = results[0]
    if q_num is not None:
        for mm in results:
            if _doc_has_ep(mm, q_num):
                best = mm
                break
    # একই ডকুমেন্ট বারবার নয় — best বাদে বাকিগুলো (লেটেস্ট-ফার্স্ট অর্ডারেই)
    others = [mm for mm in results if mm.get("doc_id") != best.get("doc_id")]
    qd = _qualities_desc(best.get("qualities") or [best.get("quality") or "HD"])
    head = (f"🎉 <b>দারুণ পছন্দ {name}!</b>\n\nআপনার কাঙ্ক্ষিত মুভি — <b>«{best['title']}»</b> আমাদের লাইব্রেরিতে রয়েছে! 😍"
            if name else
            f"🎉 <b>পাওয়া গেছে!</b>\n\n🎬 <b>«{best['title']}»</b> লাইব্রেরিতে আছে!")
    ep_line = (f"\n🎯 আপনার খোঁজা <b>{q_num}</b> নম্বর পর্বটি এই লিংকেই আছে ✅"
               if q_num is not None and _doc_has_ep(best, q_num) else "")
    # সিরিজের EP-ধাঁচের লিস্ট হলে 'Episodes', মুভির রেজোলিউশন হলে 'Quality' লেবেল
    q_label = "Episodes (নতুন→পুরনো)" if _is_series_quals(qd) else "Quality (ভালো→কম)"
    caption = (
        f"{head}{ep_line}\n\n"
        f"📺 {q_label}: <b>{' • '.join(qd)}</b>\n"
        f"📅 Year: <b>{best.get('year') or 'N/A'}</b>\n"
        f"🔗 Download Links: <b>{best.get('parts', 1)}টি</b>\n\n"
        f"👇 নিচের বাটনে ট্যাপ দিলেই মিনি-অ্যাপে সরাসরি মুভির পেজ খুলে যাবে!"
    )
    # 🎬 প্রথম বাটনেই মুভির পুরো নাম — 'Watch on Home' লেখার বদলে সার্চ দেওয়া মুভির নামটাই (ডিপ-লিংক)
    # ⚠️ টেলিগ্রাম-নিয়ম: web_app-বাটন শুধু প্রাইভেটে বৈধ — গ্রুপে পাঠালে BUTTON_TYPE_INVALID;
    # তাই গ্রুপে (in_group=True) url-বাটন: t.me/<bot>?startapp=<doc> — ট্যাপ করলে মিনি-অ্যাপই খোলে
    if APP_URL and not in_group:
        watch_row = [types.InlineKeyboardButton(text=f"🎬 {best['title']}", web_app=types.WebAppInfo(url=f"{APP_URL}?open={best['doc_id']}"))]
    else:
        watch_row = [types.InlineKeyboardButton(text=f"🎬 {best['title']}", url=f"https://t.me/{BOT_USERNAME}?startapp={best['doc_id']}")]
    kb = [watch_row]
    # 🎬 সিমিলার বাটন: ক্লিক করলেই ওই পর্ব/মুভির পেজ খুলে যাবে (টাইটেলের EP অংশ যেন দেখা যায়)
    if others:
        for o in others[0:4]:
            kb.append([types.InlineKeyboardButton(text=f"🎬 {_short_title(o['title'])}", url=f"https://t.me/{BOT_USERNAME}?startapp={o['doc_id']}")])
    kb.append([types.InlineKeyboardButton(text="📥 ডাউনলোড কিভাবে করবেন", url="https://t.me/SakibMovieBox/62")])
    # 📢 মেইন চ্যানেল — মালিকের নির্দেশ: "আমাদের মেইন চ্যানেলের লিঙ্ক সব জায়গায় হবে" (সার্চ-কার্ডসহ সব মুভি-কার্ডে)
    kb.append([types.InlineKeyboardButton(text="🚀 Join Channel", url=MAIN_CHANNEL_URL)])
    return caption, types.InlineKeyboardMarkup(inline_keyboard=kb), best

# ==========================================
# 👥 গ্রুপ-সার্চ সিস্টেম — বট যেকোনো গ্রুপে মুভির নাম পেলে উত্তর দেয়
# ⚠️ জরুরি (টেলিগ্রামের নিয়ম): বট গ্রুপের সাধারণ টেক্সট তখনই পায় যখন —
#    ① বটকে ওই গ্রুপে Admin বানানো হয় (সবচেয়ে সহজ — অ্যাডমিন বট সব মেসেজ পায়), অথবা
#    ② BotFather → /mybots → বট → Bot Settings → Group Privacy → Turn off
#    কোনোটা করা না থাকলে টেলিগ্রামই বটকে মেসেজ পাঠায় না — তখন কোড চিত হোক বা না হোক, কিছুই হবে না।
#    বট নিজের পোস্ট নিজে ডিলিট করতে অ্যাডমিন-অধিকার লাগে না — মেসেজ পেলেই এই সিস্টেম চলে।
# ==========================================
GROUP_SEARCH_TTL_SEC = 60          # গ্রুপে সার্চ-রিপ্লাই কত সেকেন্ড থাকবে (এরপর সার্চদাতার মেসেজসহ অটো-ডিলিট) — মালিকের নির্দেশে ৩০→৬০ (১ মিনিট)
GROUP_SEARCH_DEL_USER_MSG = True   # ম্যাচ-হলে সার্চদাতার মেসেজও রিপ্লাইয়ের সাথে ডিলিট হয় (বট গ্রুপে অ্যাডমিন হলে চলে); মিস-হিন্টে ইউজারের মেসেজ কখনো ডিলিট হয় না
GROUP_SEARCH_COOLDOWN = 10         # একই গ্রুপে পরপর রিপ্লাইয়ের ন্যূনতম ফাঁক (স্প্যাম-ব্রেক)
GROUP_SEARCH_MIN_LEN = 3           # এর চেয়ে ছোট টেক্সট এমনিতেই ইগনোর
# 1 দিলে কনসোলে গ্রুপ-সার্চ লগ দেখা যাবে (বট মেসেজ পাচ্ছে কি না যাচাইয়ের সহজ উপায়)
GROUP_SEARCH_DEBUG = os.getenv("GROUP_SEARCH_DEBUG", "0") == "1"

# এই সাধারণ চ্যাট-শব্দগুলো সার্চ-ম্যাচে ধরা হয় না ('রঘু ডাকাত টা দেও' → 'রঘু ডাকাত' খোঁজে)
GROUP_SEARCH_FILLERS = {
    "মুভি", "মুবি", "movie", "movies", "film", "নাম", "name", "দেখাও", "দেখো",
    "দেও", "দাও", "চাই", "chai", "লিংক", "link", "please", "pls", "plx",
    "ভাই", "bro", "কই", "এর", "টা", "টি", "দিবে", "দিবো", "দিও", "send", "do",
    "নতুন", "আছে", "হবে", "দেখি", "চলো", "কি", "কী", "নাকি", "লাগবে", "খুঁজছি",
    "খুজতেছি", "চাচ্ছি", "need", "want", "give", "old", "new", "একটা", "টার",
    # 🗣️ ভাষা/কোয়ালিটি-শব্দও চ্যাট-শব্দ — "2026 হিন্দি ডাব" জাতীয় সার্চও বটের মতোই রেসপন্স পাক
    "হিন্দি", "হিন্দী", "বাংলা", "তামিল", "তেলুগু", "ইংলিশ", "ইংরেজি", "ইংরাজি",
    "ডাব", "ডাবড", "ডাবিং", "hindi", "bangla", "bengali", "tamil", "telugu",
    "english", "dub", "dubbed", "dubbing", "hd", "full", "সিনেমা", "cinema", "ওয়েবসিরিজ",
}

group_last_reply: dict = {}        # chat_id → শেষ রিপ্লাইয়ের ts (কুলডাউনের জন্য)

# না-পাওয়া গেলে গ্রুপে একটা সফট হিন্ট যাবে কি না (0 দিলে বন্ধ; ডিফল্ট চালু — বট যেন মৃত না দেখায়)
GROUP_SEARCH_MISS_REPLY = os.getenv("GROUP_SEARCH_MISS_REPLY", "1") == "1"
GROUP_SEARCH_MISS_TTL_SEC = 0      # 0 = রিকোয়েস্ট-হিন্ট থেকে যাবে চিরদিন (মালিক পরে দেখে মুভি অ্যাড করবেন); অটো-ডিলিট চাইলে সেকেন্ড বসাও
# 🧹 মালিকের ৫ম রাউন্ড, সংশোধিত (রেফারেন্স বটের ভিডিও অনুযায়ী): প্রাইভেট-বটে ইউজারের **যেকোনো** মেসেজ
# তৎক্ষণাৎ ডিলিট হয়; মুভি-ম্যাচ পেলে রেজাল্ট-কার্ড, না-পেলে/লিঙ্ক/র‍্যান্ডম মেসেজে ছোট সতর্কবার্তা —
# সব অটো-ডিলিট-মেসেজ **১৫ সেকেন্ড** থাকে (মালিকের নির্দেশ: "যাতে ইউজাররা পড়তে পারে") — চ্যাট ক্লিন থাকে।
PRIVATE_SEARCH_TTL_SEC = 15        # প্রাইভেট-বটে সার্চ-রেজাল্ট-কার্ড ১৫ সেকেন্ডে অটো-ডিলিট (ডেলিভারি-ফাইলের del_time আলাদা)
BOT_NOTICE_TTL_SEC = 15            # সতর্কবার্তা ১৫ সেকেন্ডে অটো-ডিলিট (মালিকের নির্দেশ)
_LINKY_RE = re.compile(r"(https?://|t\.me/|telegram\.me/|telegram\.dog/|joinchat)", re.I)  # লিঙ্ক/প্রমোশন-মেসেজ চেনার প্যাটার্ন
MAIN_CHANNEL_URL = os.getenv("MAIN_CHANNEL_URL", "https://t.me/addlist/MwbWNafSFK4yZjhl")  # 📢 মেইন চ্যানেল — সব মুভি-কার্ড/অ্যালার্টের Join বাটনে

# ==========================================
# 💰 কয়েন-সিস্টেম (মালিকের ৭ম রাউন্ড — রেফারেন্স "Movies Link BD"-র আইডিয়া নিয়ে আমাদের স্টাইলে)
# ==========================================
DAILY_BONUS_COINS = 5    # 🎁 ডেইলি বোনাস — প্রতিদিন ৫ কয়েন (মালিকের ৮ম রাউন্ড: "৬০ না, ৫ কয়েন করে দিবে")
DAILY_BONUS_CD_H = 24     # ডেইলি বোনাস ২৪ ঘণ্টা পর পর
REFER_REWARD_COINS = 15   # 👥 প্রতি রেফারে রেফারার পাবে +১৫ (মালিকের ৮ম রাউন্ড: "১৫ দেবো, সে ১৫ পাবে")
REFER_JOIN_BONUS = 15     # রেফার-লিঙ্কে জয়েন করা নতুন ইউজারও +১৫ পাবে (উভয়ে সমান — মালিকের নির্দেশ)
NEW_USER_BASE_COINS = 5   # 💰 প্রত্যেক নতুন ইউজার ৫ কয়েন নিয়ে শুরু — "০ কয়েন একদম কথাই নাই" (মালিকের নির্দেশ)
GIFT_CD_H = 72            # 🎁 মিষ্টি-গিফট-বক্স ৩ দিন পর পর (মালিকের নির্দেশ: "১ম ৩ দিন যাবে না, ৪ দিনের মাথায় আবার আসবে")
GIFT_FEED_MAX = 30        # লাইভ-ফিডে সর্বশেষ ৩০টা ওপেন-ইভেন্ট রাখা হয়
# 👑 VIP প্যাকেজ (দিন, কয়েন) — ওদের ৫০/১৩০/২৮০/১০০০; মালিকের নির্দেশ: "১ দিনে ৫০-ই রাখবো, ৩ দিনের জন্য একটু বেশি"
VIP_PLANS = {"1": (1, 50), "3": (3, 140), "7": (7, 310), "30": (30, 1100)}

# 🎬 মালিকের ১০ম রাউন্ড — মুভি আনলক-সিস্টেম (রেফারেন্স অ্যাপের আইডিয়া, আমাদের স্টাইলে):
# • ডিফল্টে ৪টা অ্যাড (প্রতিটা ~১০ সেকেন্ড) দেখলে ওই মুভি/সিরিজের সব কোয়ালিটি আনলক (মালিক: "আমরা ৪টা অ্যাডস দেবো, ১০ সেকেন্ড করে")
# • অ্যাডমিন মুভি-এডিটে প্রতি মুভি/সিরিজে অ্যাড-সংখ্যা ম্যানুয়ালি সেট করতে পারবেন (ads_required — একই টাইটেলের সব ডকে)
# • ৩০ কয়েন দিলে সাথে সাথেই সব কোয়ালিটি আনলক; VIP ইউজার সবসময় আনলকড (গেট-ফ্রি)
# • আনলক ২৪ ঘণ্টা পর্যন্ত (user.unlocked_movies + unlocked_movies_at) — ২৪ ঘণ্টা পর আবার লক
DEFAULT_UNLOCK_ADS = 4
UNLOCK_COINS_PRICE = 30
UNLOCK_AD_MIN_GAP = 9  # ⏱️ পরপর দুই অ্যাড-কাউন্টের ন্যূনতম ফাঁক (সেকেন্ড) — ১০ সেকেন্ড নিয়মের সার্ভার-প্রহরী
UNLOCK_TTL_HOURS = 24  # 🔓 মালিকের নিয়ম: বিজ্ঞাপন/কয়েন দিয়ে আনলক **২৪ ঘণ্টা** ফ্রি — তারপর আবার লক (VIP সবসময় আনলকড)
# 🎁 মিষ্টি-বক্সের প্রাইজ-টেবিল (কয়েন, ওয়েট%): ৯২% সময় ৫–২০ কয়েন; ২৫ কয়েন ৬%, জ্যাকপট ৫০ মাত্র ২% —
# মালিকের নির্দেশ: "২৫ কয়েনটা বেশিরভাগ দেওয়া যাবে না"
_GIFT_PRIZES = [(5, 18), (8, 16), (10, 15), (12, 13), (15, 12), (18, 10), (20, 8), (25, 6), (50, 2)]

def _gift_roll():
    """🎁 ওয়েটেড-র‍্যান্ডম প্রাইজ — বেশিরভাগ সময় ৫–২০, কদাচিৎ বড় প্রাইজ"""
    total = sum(w for _, w in _GIFT_PRIZES)
    r = random.uniform(0, total)
    upto = 0.0
    for coins, w in _GIFT_PRIZES:
        upto += w
        if r <= upto:
            return coins
    return 5

def _spam_warn_text():
    """বটে র‍্যান্ডম মেসেজ/লিঙ্ক/না-পাওয়া-সার্চের সতর্কবার্তা — শর্টকাটে (মালিকের নির্দেশ: "আরেকটু শর্টকাটে দিবা,
    এত পড়া না লাগে") — ৩ লাইন: ① বটে মেসেজ/লিঙ্ক নয় ② আগে সার্চ, না পেলে Request ③ ১৫ সেকেন্ডে ডিলিট"""
    return ("🚫 <b>বটে কোনো মেসেজ বা লিঙ্ক শেয়ার করবেন না!</b>\n\n"
            "🔍 আগে অ্যাপ ওপেন করে মুভি সার্চ করুন — না পেলে নিচের <b>Request</b> বাটনে মুভি রিকোয়েস্ট করুন 👇\n\n"
            "⏳ এই মেসেজটি ১৫ সেকেন্ড পরে মুছে যাবে।")

def _warn_kb():
    """সতর্কবার্তার ঠিক ২ বাটন (মালিকের নির্দেশ: "জাস্ট এই দুইটা বাটন থাকলেই হবে" — চ্যানেল/Watch Now নয়):
    ① 🔍 আগে সার্চ করে দেখুন → মিনি-অ্যাপ (ওদের "আগে সার্চ করো"-বাটনের মতো) ② 📝 মুভি রিকোয়েস্ট করুন →
    ?request=1 দিয়ে অ্যাপ খুললেই রিকোয়েস্ট-পেজ (মোডাল) ওপেন হয়ে যাবে।"""
    kb = []
    if APP_URL:
        kb.append([types.InlineKeyboardButton(text="🔍 আগে সার্চ করে দেখুন", web_app=types.WebAppInfo(url=APP_URL))])
        kb.append([types.InlineKeyboardButton(text="📝 মুভি রিকোয়েস্ট করুন", web_app=types.WebAppInfo(url=f"{APP_URL}?request=1"))])
    else:
        kb.append([types.InlineKeyboardButton(text="🚀 Join Channel", url=MAIN_CHANNEL_URL)])
    return types.InlineKeyboardMarkup(inline_keyboard=kb) if kb else None

async def _bot_notice(uid: int, text: str, ttl_sec: int = BOT_NOTICE_TTL_SEC, reply_markup=None):
    """ছোট নোটিশ পাঠায় + ttl সেকেন্ড পর অটো-ডিলিট (টাইমার + auto_delete-রেকর্ড — বট রিস্টার্ট হলেও ওয়ার্কার মুছবে)"""
    try:
        sent = await bot.send_message(uid, text, parse_mode="HTML", reply_markup=reply_markup, disable_web_page_preview=True)
    except Exception:
        return None
    if sent and ttl_sec and ttl_sec > 0:
        try: await db.auto_delete.insert_one({"chat_id": uid, "message_id": sent.message_id, "delete_at": datetime.datetime.utcnow() + datetime.timedelta(seconds=ttl_sec)})
        except Exception: pass
        async def _zap(cid=uid, mid=sent.message_id, ttl=ttl_sec):
            await asyncio.sleep(ttl)
            try: await bot.delete_message(cid, mid)
            except Exception: pass
            try: await db.auto_delete.delete_many({"chat_id": cid, "message_id": mid})
            except Exception: pass
        asyncio.create_task(_zap())
    return sent

# ── 🌐 ল্যাটিন↔বাংলা ট্রান্সলিট-ফলব্যাক: ব্যঞ্জন-কঙ্কাল ম্যাচিং ──
# "Raghu Dakat" (ইংরেজি অক্ষরে) দিয়েও "রঘু ডাকাত"-এর মতো বাংলা টাইটেল ধরতে:
# স্বর/কার বাদ দিয়ে শুধু ব্যঞ্জন নিয়ে তুলনা — raghu→rgh, রঘু→rgh ✓ ; dakat→dkt, ডাকাত→dkt ✓
_BN_CONS = {
    "ক": "k", "খ": "kh", "গ": "g", "ঘ": "gh", "ঙ": "ng",
    "চ": "ch", "ছ": "chh", "জ": "j", "ঝ": "jh", "ঞ": "n",
    "ট": "t", "ঠ": "th", "ড": "d", "ঢ": "dh", "ণ": "n",
    "ত": "t", "থ": "th", "দ": "d", "ধ": "dh", "ন": "n",
    "প": "p", "ফ": "ph", "ব": "b", "ভ": "bh", "ম": "m",
    "য": "j", "র": "r", "ল": "l", "শ": "sh", "ষ": "sh",
    "স": "s", "হ": "h", "ড়": "r", "ঢ়": "rh", "য়": "y",
    "ৎ": "t", "জ়": "z",
}
_BN_SKIP = set("অআইঈউঊঋএঐওঔ" + "ািীুূৃেৈোৌ" + "ংঃঁ্ৗ়")

def _bn_skeleton(w: str) -> str:
    # 🪄 য-ফলা (ব্য/প্য/ক্য/ম্য — হসন্ত+য) বাদ: 'ব্যাচেলর'→'bchlr' == 'bachelor'-কঙ্কাল
    out, prev_hasanta = [], False
    for ch in w:
        if ch in _BN_SKIP:
            prev_hasanta = (ch == "্"); continue
        if ch == "য" and prev_hasanta:
            prev_hasanta = False; continue
        prev_hasanta = False
        out.append(_BN_CONS.get(ch, ""))
    return "".join(out)

def _lat_skeleton(w: str) -> str:
    return "".join(ch for ch in w.lower() if ch.isalpha() and ch not in "aeiou")

def _word_skeleton(w: str) -> str:
    # বাংলা-অক্ষরের শব্দ হলে বাংলা-কঙ্কাল, নাহলে ল্যাটিন-কঙ্কাল
    if any("\u0980" <= ch <= "\u09FF" for ch in w): return _bn_skeleton(w)
    return _lat_skeleton(w)

def _title_words(t: str):
    return [tw for tw in re.split(r"[^\w\u0980-\u09FF]+", (t or "").lower()) if tw]

def _skeleton_hit(words, titles):
    """কুয়েরির সব নির্ভরযোগ্য শব্দ-কঙ্কাল যে টাইটেলে মেলে, সেই টাইটেল ফেরত; না মিললে None"""
    qsk = [(w, _word_skeleton(w)) for w in words]
    # ২-অক্ষরের নিচে কঙ্কাল অনির্ভরযোগ্য; এক-অক্ষর-পুনরাবৃত্তি ('rrr'→"rrr") জাঙ্ক — ম্যাচে নেওয়া হয় না
    qsk = [(w, s) for w, s in qsk if len(s) >= 2 and len(set(s)) >= 2]
    if not qsk: return None
    best, best_score = None, 0
    import difflib
    for t in titles:
        twords = _title_words(t)
        tsk = [_word_skeleton(tw) for tw in twords]
        score = 0
        for w, s in qsk:
            hitw = False
            for tw, ts in zip(twords, tsk):
                # সরাসরি সমান / অন্তর্ভুক্ত / কঙ্কাল-ফাজি ('পয়েন্ট'→'pynt'≈'pnt'=point) — বানান-ভুলও ধরা পড়ে
                if ts and (s == ts or (len(s) >= 3 and s in ts)
                           # কঙ্কাল-ফাজি শুধু বাংলা-কুয়েরিতে (ক্রস-স্ক্রিপ্ট 'পয়েন্ট'≈'point') —
                           # ল্যাটিন-জাঙ্ক ('rrr') এই পথে ঢুকতে পারে না
                           or (any("\u0980" <= c <= "\u09ff" for c in w) and len(s) >= 3 and len(ts) >= 3
                               and difflib.SequenceMatcher(None, s, ts).ratio() >= 0.75)):
                    hitw = True; break
            if hitw: score += 1
            else: score = -99; break    # একটা শব্দও না মিললে ওই টাইটেল বাতিল
        if score > best_score: best, best_score = t, score
    return best

async def _similar_buttons(words, limit=4):
    """🎁 মিস-রিপ্লাইয়ের 'সিমিলার মুভি' বাটন-লিস্ট — সংখ্যা/পর্ব-টোকেন বাদ দিয়ে ভিত্তি-শব্দে শিথিল সার্চ;
    বানান-ভুলের ফাজি search_movies_smart-এর ভেতরেই চলে, না পেলে শব্দ-প্রতি ও কঙ্কাল-ফলব্যাক।
    খালি লিস্ট ফেরত = কোনো বাটন নেই (শুধু টেক্সট-হিন্ট)।"""
    core = [w for w in (words or []) if not w.isdigit() and not re.match(r"(?i)^(ep|eps|episode|ap|bp|part|pt)$", w)]
    res = []
    if core:
        res = await search_movies_smart(" ".join(core), enforce_digits=False)
    if not res:
        for w in sorted(core, key=len, reverse=True):
            res = await search_movies_smart(w, enforce_digits=False)
            if res: break
    if not res:
        try:
            rows = await db.movies.aggregate([{"$sort": {"created_at": -1}}, {"$limit": 500}, {"$project": {"title": 1, "_id": 0}}]).to_list(500)
        except Exception: rows = []
        titles = [r.get("title") or "" for r in rows if r.get("title")]
        hit = _skeleton_hit(core or (words or []), titles) if titles else None
        if hit: res = await search_movies_smart(_base_name_of(hit), enforce_digits=False)
    kb = []
    for mm in (res or [])[:limit]:
        kb.append([types.InlineKeyboardButton(text=f"🎬 {_short_title(mm['title'])}", url=f"https://t.me/{BOT_USERNAME}?startapp={mm.get('doc_id')}")])
    if kb:
        kb.append([types.InlineKeyboardButton(text="📥 ডাউনলোড কিভাবে করবেন", url="https://t.me/SakibMovieBox/62")])
    return kb

@dp.message(lambda m: m.chat.type == "private" and m.from_user.id not in admin_cache)
async def handle_user_messages(m: types.Message):
    uid = m.from_user.id
    name = m.from_user.first_name or "Friend"

    async def _zap_user_msg():
        # 🗑 ইউজারের মেসেজ তৎক্ষণাৎ ডিলিট (প্রাইভেটে বট ইউজারের যেকোনো মেসেজ ডিলিট করতে পারে) —
        # ডিলিট ব্যর্থ হলেও (পুরনো মেসেজ/রাইটস) বাকি ফ্লো ঠিকভাবে চলবে
        try: await m.delete()
        except Exception: pass

    # 🚫 টেক্সট না-হলে (ফাইল/ফটো/স্টিকার/ভয়েস/কন্টাক্ট...) — তৎক্ষণাৎ ডিলিট + সতর্কবার্তা (১০ সেকেন্ডে অটো-ডিলিট)
    if m.content_type not in ['text']:
        await _zap_user_msg()
        await _bot_notice(uid, _spam_warn_text(), reply_markup=_warn_kb())
        return
    q = (m.text or "").strip()
    if not q or q.startswith("/"): return

    # 🔗 উল্টাপাল্টা লিঙ্ক/প্রমোশন-মেসেজ — সার্চ-কোয়েরি নয়: তৎক্ষণাৎ ডিলিট + সতর্কবার্তা (রেফারেন্স বটের মতো বট ক্লিন থাকে)
    if _LINKY_RE.search(q):
        await _zap_user_msg()
        await _bot_notice(uid, _spam_warn_text(), reply_markup=_warn_kb())
        return

    # 🗑 সার্চ-মেসেজটাও সাথে সাথে ডিলিট (মালিকের নির্দেশ: "মেসেজটা কেটে সাথে সাথে মুভিটা দেখাই")
    await _zap_user_msg()
    results = await search_movies_smart(q)
    if results:
        # 🔍 লেটেস্ট-ফার্স্ট + সিমিলার বাটনসহ রেন্ডার ('AP30'-স্টাইল এপিসোড ম্যাচও ধরা হয়)
        # 🎯 প্রাইভেটে in_group=False → web_app ?open= বাটন: ট্যাপ করলেই মিনি-অ্যাপ **সরাসরি ওই মুভির পেজে**
        # খুলে যাবে (হোম-পেজে নয় — মালিকের নির্দেশ: "সরাসরি মুভি পোস্টারে চলে যায়")।
        caption, markup, best = build_search_reply(results, q, name, in_group=False)
        sent = None
        try:
            if best.get("photo_id"):
                sent = await bot.send_photo(uid, photo=best["photo_id"], caption=caption, parse_mode="HTML", reply_markup=markup)
            else:
                sent = await m.answer(caption, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            try:
                sent = await m.answer(caption, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)
            except Exception: pass
        # ⏱ প্রাইভেট-সার্চ-রেজাল্ট-কার্ড ১০ সেকেন্ডে অটো-ডিলিট (টাইমার + auto_delete-রেকর্ড — রিস্টার্ট হলেও ওয়ার্কার মুছবে;
        # মালিকের নির্দেশ — রেফারেন্স বটের মতো রেজাল্ট দেখিয়ে ১০ সেকেন্ডে মুছে চ্যাট ক্লিন রাখা)
        if sent:
            try:
                await db.auto_delete.insert_one({"chat_id": uid, "message_id": sent.message_id, "delete_at": datetime.datetime.utcnow() + datetime.timedelta(seconds=PRIVATE_SEARCH_TTL_SEC)})
            except Exception: pass
            async def _zap_private(chat_id=uid, msg_id=sent.message_id):
                await asyncio.sleep(PRIVATE_SEARCH_TTL_SEC)
                try: await bot.delete_message(chat_id, msg_id)
                except Exception: pass
                try: await db.auto_delete.delete_many({"chat_id": chat_id, "message_id": msg_id})
                except Exception: pass
            asyncio.create_task(_zap_private())
        return
    # ❌ পাওয়া যায়নি / র‍্যান্ডম লেখা → সতর্কবার্তা ("বটে কোনো মেসেজ বা লিঙ্ক শেয়ার করবেন না!" —
    # ১০ সেকেন্ডে অটো-ডিলিট; রেফারেন্স বটের মতোই)। অ্যাডমিন-পিং নেই — মুভি-রিকোয়েস্ট মিনি-অ্যাপের
    # Request/সাপোর্ট-মেনু থেকেই আসে (মালিকের নির্দেশ: "বটের মেসেজ থেকে রিকোয়েস্ট আর আসবে না")।
    await _bot_notice(uid, _spam_warn_text(), reply_markup=_warn_kb())

# ── 👥 গ্রুপ-সার্চ হ্যান্ডলার: গ্রুপের সাধারণ টেক্সট মেসেজ ──
# বট মেসেজ পেলেই সার্চ করে (কোনো অ্যাডমিন-গেট নেই); আসল নাম-ম্যাচ না হলে চুপ থাকে —
# তাই গ্রুপের র্যান্ডম কথাবার্তায় বট হস্তক্ষেপ করে না।
@dp.message(lambda m: m.chat.type in ("group", "supergroup")
            and m.from_user is not None
            and (m.text or "").strip() and not (m.text or "").strip().startswith("/"))
async def handle_group_search(m: types.Message):
    q = (m.text or "").strip()
    # বটের নিজের মেসেজ / লিংকড-চ্যানেলের ফরোয়ার্ড বাদ; তবে anonymous-admin (গ্রুপের নামে পোস্ট) গ্রহণ
    if m.from_user.is_bot:
        sc = m.sender_chat
        if not (sc and sc.id == m.chat.id and sc.type in ("group", "supergroup")): return
        s_name, s_id, s_linked = (sc.title or "অ্যাডমিন"), sc.id, False
    else:
        s_name, s_id, s_linked = m.from_user.first_name or "বন্ধু", m.from_user.id, True
    if len(q) < GROUP_SEARCH_MIN_LEN or len(q) > 60: return
    chat_id = m.chat.id
    if GROUP_SEARCH_DEBUG: print(f"👥 গ্রুপ-সার্চ [{chat_id}] {s_name}: {q!r}", flush=True)

    # 🔍 চ্যাট-শব্দ বাদ দিয়ে আসল নামটা বের করে সেটাই সার্চ — র‍্যাঙ্কিংও তখন শুদ্ধ হয়
    # 🔢 এপিসোড-কোয়ারি ('EP 130'/'AP30') বটের (প্রাইভেট) মতোই রেসপন্স পাক — ম্যাচ-রায় পর্ব-নম্বর দিয়ে হবে
    m_ep = re.search(r"\b(?:ep|eps|episode|ap|bp|part|pt)\s*[._-]*\s*(\d{1,3})", q.lower())
    ep_num = int(m_ep.group(1)) if m_ep else None
    # 🔢 আসল কোয়ারির সব সংখ্যা — ফলব্যাক-ম্যাচ যাচাইতেও কাজে লাগে
    q_digits = sorted({int(x) for x in re.findall(r"(?<!\d)(\d{1,4})(?!\d)", q.lower())})
    # 🔢 সংখ্যা-টোকেনও রাখা হয় ('Kgf 2'-এর '2') — সার্চ ও ম্যাচ-রায় দুটোতেই সংখ্যা সম্মানিত হয়
    words = [w for w in re.split(r"\s+", q.lower()) if w and w not in GROUP_SEARCH_FILLERS and (len(w) >= 2 or w.isdigit())]
    if not words:
        if GROUP_SEARCH_DEBUG: print("👥 → শুধু চ্যাট-শব্দ → চুপ", flush=True)
        return
    s_query = " ".join(words)

    # ── ধাপ ১: সরাসরি সার্চ ──
    res = await search_movies_smart(s_query)
    hit = None
    ok = False
    if res:
        # 🔢 ep-টোকেন-কোয়ারিতে ম্যাচ-রায় পর্ব-নম্বর দিয়ে ('EP 130' → 'EP 129-134' রেঞ্জের ডকও ম্যাচ — বটের মতো)
        ok = any(_doc_has_ep(mm, ep_num) for mm in res) if ep_num is not None else (
            any(_tok_in_title(words[0], (mm.get("title") or "").lower()) for mm in res) if len(words) == 1
            else any(all(_tok_in_title(w, (mm.get("title") or "").lower()) for w in words) for mm in res))

    # ── ধাপ ২: ল্যাটিন-অক্ষরে লেখা সার্চও বাংলা টাইটেল ধরুক — ব্যঞ্জন-কঙ্কাল ফলব্যাক ──
    if not ok:
        try:
            cand_rows = await db.movies.aggregate([
                {"$sort": {"created_at": -1}}, {"$limit": 500}, {"$project": {"title": 1, "_id": 0}}
            ]).to_list(500)
        except Exception as e:
            if GROUP_SEARCH_DEBUG: print(f"👥 → ফলব্যাক-লিস্ট আনতে ব্যর্থ: {e}", flush=True)
            cand_rows = []
        cand_titles = []
        for r in cand_rows:
            t = r.get("title") or (r.get("_id") if isinstance(r.get("_id"), str) else "") or ""
            if t: cand_titles.append(t)
        hit = _skeleton_hit(words, cand_titles) if cand_titles else None
        if GROUP_SEARCH_DEBUG:
            print(f"👥 → সরাসরি ম্যাচ নেই ({s_query!r}) → ট্রান্সলিট-ফলব্যাক → {hit!r}", flush=True)
        if hit:
            # 🎯 ফলব্যাক-হিটের ভিত্তি-নামে (EP/সাল কেটে) সার্চ — সিরিজের সব পর্ব/সিজন-লিস্ট আসে (বটের মতো), শুধু একটা নয়
            res = await search_movies_smart(_base_name_of(hit))
            if not res:
                res = await search_movies_smart(hit)
            # 🔢 আসল কোয়ারির সংখ্যা ফলাফলে না-থাকলে ভুয়া-ম্যাচ ('KGF2' → KGF Chapter 1 নয়) — মিস যাবে
            if res and q_digits:
                res = [mm for mm in res if all(_doc_has_ep(mm, d) for d in q_digits)]
            ok = bool(res)
            if GROUP_SEARCH_DEBUG: print(f"👥 → ফলব্যাক-ম্যাচ {hit!r} → {'ফলাফল মিলেছে' if ok else 'ফলাফল খালি'}", flush=True)

    # ── ধাপ ৩: কিছুই না পেলে ফ্রেন্ডলি হিন্ট (বট যেন মৃত না দেখায়) ──
    if not ok:
        if GROUP_SEARCH_DEBUG: print(f"👥 → কিছুই পাওয়া যায়নি ({s_query!r}) → {'হিন্ট যাবে' if GROUP_SEARCH_MISS_REPLY else 'চুপ'}", flush=True)
        if not GROUP_SEARCH_MISS_REPLY: return
        # অবিশ্বস্ত শব্দ-কঙ্কাল (যেমন 'Haa'→'h') হলে হিন্ট দিয়ে সুবিধা না — চুপ;
        # 🔢 সংখ্যা-টোকেন ('Kgf 2'-এর '2') কঙ্কাল খালি হয় স্বাভাবিকভাবেই — ওগুলো চুপ-রায়ে গণ্য নয়
        if any(len(_word_skeleton(w)) < 2 for w in words if not w.isdigit()):
            if GROUP_SEARCH_DEBUG: print("👥 → শব্দ-কঙ্কাল অবিশ্বস্ত → চুপ", flush=True)
            return
        now = time.time()
        if now - group_last_reply.get(chat_id, 0) < GROUP_SEARCH_COOLDOWN: return
        # 🎁 নতুন মিস-ফরম্যাট (মালিকের নির্দেশ): রিকোয়েস্ট-নিশ্চয়তা + নিচে সিমিলার-মুভির বাটন-লিস্ট —
        # প্রাইভেট-/start-লাইন ও বানান-মেলানো-লাইন বাদ; হিন্ট আগের মতোই স্থায়ী (মালিক দেখে মুভি অ্যাড করবেন)
        sim_kb = await _similar_buttons(words)
        hint = (f"😔 <b>«{html.escape(q)}»</b> — এই মুভিটি আমাদের ডাটাবেসে নেই!\n\n"
                "✅ আপনার চাহিদার এই মুভিটি খুব শীঘ্রই আমাদের ডাটাবেসে অ্যাড করে দেওয়া হবে — পুনরায় চেষ্টা করবেন। 🙏"
                + ("\n\n🎁 তবে আপনি চাইলে নিচের <b>সিমিলার মুভিগুলো</b> দেখতে পারেন 👇" if sim_kb else ""))
        try:
            sent_hint = await bot.send_message(chat_id, hint, parse_mode="HTML",
                                               reply_markup=types.InlineKeyboardMarkup(inline_keyboard=sim_kb) if sim_kb else None,
                                               disable_web_page_preview=True)
            # ⏱ সিমিলার-বাটন-লিস্ট গ্রুপ-TTL (১ মিনিট) পর সরে যাবে — মিস-মেসেজের লেখা স্থায়ী থাকে;
            # reply_markup বাদ দিলে শুধু বাটন-অংশটা মুছে যায় (মালিকের নির্দেশ)
            if sim_kb and sent_hint:
                async def _zap_miss_sim(chat_id=chat_id, msg_id=sent_hint.message_id):
                    await asyncio.sleep(GROUP_SEARCH_TTL_SEC)
                    try: await bot.edit_message_reply_markup(chat_id=chat_id, message_id=msg_id)
                    except Exception: pass
                asyncio.create_task(_zap_miss_sim())
        except Exception as e:
            if GROUP_SEARCH_DEBUG: print(f"👥 → হিন্ট পাঠানো গেল না: {e}", flush=True)
            return
        group_last_reply[chat_id] = now
        # 📌 রিকোয়েস্ট-হিন্ট: ইউজারের মেসেজ ও হিন্ট — দুটোই থেকে যায় (মালিক পরে দেখে মুভি অ্যাড করবেন)।
        # অটো-ডিলিট চাইলে GROUP_SEARCH_MISS_TTL_SEC > 0 করুন।
        if GROUP_SEARCH_MISS_TTL_SEC > 0:
            del_at = datetime.datetime.utcnow() + datetime.timedelta(seconds=GROUP_SEARCH_MISS_TTL_SEC)
            try:
                await db.auto_delete.insert_one({"chat_id": chat_id, "message_id": sent_hint.message_id, "delete_at": del_at})
            except Exception: pass
            async def _zap_hint():
                await asyncio.sleep(GROUP_SEARCH_MISS_TTL_SEC)
                try: await bot.delete_message(chat_id, sent_hint.message_id)
                except Exception: pass
                try: await db.auto_delete.delete_many({"chat_id": chat_id, "message_id": sent_hint.message_id})
                except Exception: pass
            asyncio.create_task(_zap_hint())
        if GROUP_SEARCH_DEBUG: print(f"👥 → রিকোয়েস্ট-হিন্ট গেছে (msg {sent_hint.message_id}) — ইউজারের মেসেজ থেকে যাবে", flush=True)
        return

    # ⏱ কুলডাউন — একই গ্রুপে টানা টানা রিপ্লাই নয়
    now = time.time()
    if now - group_last_reply.get(chat_id, 0) < GROUP_SEARCH_COOLDOWN: return

    # 🏷️ সার্চদাতার নাম মেনশন (anonymous-admin হলে সাদামাটা নাম — চ্যাট-আইডি লিংক করা যায় না)
    g_mention = (f"<a href='tg://user?id={s_id}'>{html.escape(s_name)}</a>" if s_linked else html.escape(s_name))
    caption, markup, best = build_search_reply(res, hit or s_query, name=g_mention, in_group=(m.chat.type != "private"))
    sent = None
    try:
        if best.get("photo_id"):
            sent = await bot.send_photo(chat_id, photo=best["photo_id"], caption=caption, parse_mode="HTML", reply_markup=markup)
        else:
            sent = await bot.send_message(chat_id, caption, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)
    except Exception as e:
        if GROUP_SEARCH_DEBUG: print(f"👥 → পোস্টার-পোস্ট ব্যর্থ ({e}) → টেক্সট-ফলব্যাক", flush=True)
        try:
            sent = await bot.send_message(chat_id, caption, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)
        except Exception as e2:
            if GROUP_SEARCH_DEBUG: print(f"👥 → রিপ্লাই পাঠানোই গেল না: {e2}", flush=True)
            return
    if sent is None: return
    group_last_reply[chat_id] = now
    if GROUP_SEARCH_DEBUG: print(f"👥 → রিপ্লাই গেছে (msg {sent.message_id})", flush=True)

    # ⏲ ১ মিনিট পর অটো-ডিলিট:
    #   ① মঙ্গোর auto_delete রেকর্ড → auto_delete_worker (বট রিস্টার্ট হলেও ডিলিট হবে)
    #   ② সাথে সাথে একটা টাইমার-টাস্ক → ঠিক GROUP_SEARCH_TTL_SEC পরপরই ডিলিট + রেকর্ড মুছে দেয়
    del_at = datetime.datetime.utcnow() + datetime.timedelta(seconds=GROUP_SEARCH_TTL_SEC)
    ids = [sent.message_id]
    if GROUP_SEARCH_DEL_USER_MSG:
        ids.append(m.message_id)
        try: await db.auto_delete.insert_one({"chat_id": chat_id, "message_id": m.message_id, "delete_at": del_at})
        except Exception: pass
    try:
        await db.auto_delete.insert_one({"chat_id": chat_id, "message_id": sent.message_id, "delete_at": del_at})
    except Exception: pass

    async def _zap():
        await asyncio.sleep(GROUP_SEARCH_TTL_SEC)
        for mid in ids:
            try: await bot.delete_message(chat_id, mid)
            except Exception: pass
        try:
            await db.auto_delete.delete_many({"chat_id": chat_id, "message_id": {"$in": ids}})
        except Exception: pass

    asyncio.create_task(_zap())

@dp.callback_query(F.data.startswith("reply_"))
async def reply_to_user_callback(c: types.CallbackQuery, state: FSMContext):
    if c.from_user.id not in admin_cache: return
    user_id = int(c.data.split("_")[1])
    await state.set_state(AdminStates.waiting_for_reply)
    await state.update_data(reply_user_id=user_id)
    await c.message.answer("✍️ আপনার মেসেজ লিখুন (রিপ্লাই দেওয়ার জন্য):")
    await c.answer()

@dp.message(AdminStates.waiting_for_reply)
async def send_reply_to_user(m: types.Message, state: FSMContext):
    data = await state.get_data()
    user_id = data.get("reply_user_id")
    await state.clear()
    if user_id:
        try:
            await m.copy_to(chat_id=user_id)
            await m.answer("✅ রিপ্লাই পাঠানো হয়েছে!")
        except:
            await m.answer("❌ রিপ্লাই পাঠাতে ব্যর্থ হয়েছে।")

# ==========================================
# 7. Admin Commands & Movie Upload
# ==========================================
@dp.message(Command("cancel"))
async def cancel_cmd(m: types.Message, state: FSMContext):
    if m.from_user.id not in admin_cache: return
    # 🆕 পেন্ডিং ব্যাচ-সামারি টাইমারও বাতিল — /cancel দেওয়ার পরে আর স্ট্রে মেসেজ যাবে না
    _cancel_batch_timer((m.chat.id, m.from_user.id))
    await state.clear()
    await m.answer("❌ বর্তমান প্রসেস বাতিল করা হয়েছে!", parse_mode="HTML")

@dp.message(Command("protect"))
async def toggle_protect(m: types.Message):
    if m.from_user.id not in admin_cache: return
    cfg = await db.settings.find_one({"id": "protect_content"})
    current = cfg.get("status", False) if cfg else False
    new_status = not current
    await db.settings.update_one({"id": "protect_content"}, {"$set": {"status": new_status}}, upsert=True)
    status_text = "অন 🔒" if new_status else "অফ 🔓"
    await m.answer(f"✅ ফরোয়ার্ড প্রোটেকশন এখন <b>{status_text}</b>", parse_mode="HTML")

@dp.message(Command("setadcount"))
async def set_ad_count(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        count = int(m.text.split()[1])
        if count < 1: count = 1
        await db.settings.update_one({"id": "ad_count"}, {"$set": {"value": count}}, upsert=True)
        await m.answer(f"✅ অ্যাড সংখ্যা <b>{count}</b> এ সেট করা হয়েছে।", parse_mode="HTML")
    except: await m.answer("⚠️ /setadcount 2 (প্রতি আনলকে কতগুলো অ্যাড দেখাবে)", parse_mode="HTML")

@dp.message(Command("settime"))
async def set_delete_time(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        minutes = int(m.text.split()[1])
        await db.settings.update_one({"id": "del_time"}, {"$set": {"minutes": minutes}}, upsert=True)
        await m.answer(f"✅ অটো-ডিলিট টাইম <b>{minutes} মিনিট</b> এ সেট করা হয়েছে।", parse_mode="HTML")
    except: await m.answer("⚠️ /settime 60 (মিনিট লিখুন)", parse_mode="HTML")

@dp.message(Command("addlink"))
async def add_link_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        url = m.text.split(" ", 1)[1].strip()
        await db.settings.update_one({"id": "direct_links"}, {"$addToSet": {"links": url}}, upsert=True)
        await m.answer("✅ অ্যাড জোন লিংক অ্যাড হয়েছে।", parse_mode="HTML")
    except: await m.answer("⚠️ /addlink url", parse_mode="HTML")

@dp.message(Command("addadultlink"))
async def add_adult_link_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        url = m.text.split(" ", 1)[1].strip()
        await db.settings.update_one({"id": "adult_direct_links"}, {"$addToSet": {"links": url}}, upsert=True)
        await m.answer("✅ ১৮+ অ্যাড লিংক অ্যাড হয়েছে।", parse_mode="HTML")
    except: await m.answer("⚠️ /addadultlink url", parse_mode="HTML")

@dp.message(Command("dellink"))
async def del_link_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        url = m.text.split(" ", 1)[1].strip()
        await db.settings.update_one({"id": "direct_links"}, {"$pull": {"links": url}})
        await m.answer("🗑️ অ্যাড জোন লিংক ডিলিট হয়েছে।", parse_mode="HTML")
    except: await m.answer("⚠️ /dellink url", parse_mode="HTML")

@dp.message(Command("ads"))
async def list_ads_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    dl_cfg = await db.settings.find_one({"id": "direct_links"}); links = dl_cfg.get("links", []) if dl_cfg else []
    adl_cfg = await db.settings.find_one({"id": "adult_direct_links"}); alinks = adl_cfg.get("links", []) if adl_cfg else []
    ac_cfg = await db.settings.find_one({"id": "ad_count"}); ad_count = ac_cfg.get("value", 1) if ac_cfg else 1
    aw_cfg = await db.settings.find_one({"id": "ad_wait"}); ad_wait = aw_cfg.get("value", 10) if aw_cfg else 10
    ww_cfg = await db.settings.find_one({"id": "watch_wait"}); watch_wait = ww_cfg.get("value", 5) if ww_cfg else 5
    bd_cfg = await db.settings.find_one({"id": "bcast_del"}); bdel = bd_cfg.get("value", 72) if bd_cfg else 72
    bdel_text = "অফ (কখনো ডিলিট হবে না)" if bdel == 0 else f"{bdel} ঘণ্টা"
    text = (f"💰 <b>বর্তমান অ্যাড সেটিংস</b>\n\n"
            f"🔗 সাধারণ ডাইরেক্ট লিংক: <b>{len(links)}</b>টি\n"
            f"🔴 ১৮+ ডাইরেক্ট লিংক: <b>{len(alinks)}</b>টি\n"
            f"🎲 র‍্যান্ডম সিস্টেম চালু: প্রতিবার ক্লিকে পুল থেকে র‍্যান্ডম লিংক — সেইম লিংক পরপর দুইবার যায় না\n"
            f"🎯 প্রতি আনলকে অ্যাড সংখ্যা: <b>{ad_count}</b>টি\n"
            f"⏱️ ডাউনলোড গেটে অপেক্ষার সময়: <b>{ad_wait} সেকেন্ড</b>\n"
            f"🎬 Watch Now গেটে অপেক্ষার সময়: <b>{watch_wait} সেকেন্ড</b>\n"
            f"📢 ব্রডকাস্ট অটো-ডিলিট: <b>{bdel_text}</b>\n\n"
            f"<i>কমান্ড: /addlink, /dellink, /addadultlink, /setadcount, /setadwait, /setwatchwait, /setbcastdel</i>\n\n"
            f"<i>💡 টিপস: ব্যানার ইম্প্রেশন এখন শুধু ইউজারের চোখে আসা ব্যানারেরই গোনা হয় — লুকানো মোডালের "
            f"মৃত ইম্প্রেশন আর অদেখা ফিড-ব্যানার লোড বন্ধ করা হয়েছে। ইম্প্রেশন কমে গেলেও প্রতি ইম্প্রেশনের ভ্যালু বাড়বে, "
            f"তাই মোট CPM ওঠার কথা। আর ডাইরেক্ট লিংক র‍্যান্ডমলি ঘুরিয়ে দেওয়া ঠিকই আছে — এতে CPM পড়ে না।</i>")
    if links:
        text += "\n\n🔗 <b>সাধারণ লিংক লিস্ট:</b>\n" + "\n".join(f"{i+1}. <code>{l}</code>" for i, l in enumerate(links))
    if alinks:
        text += "\n\n🔴 <b>১৮+ লিংক লিস্ট:</b>\n" + "\n".join(f"{i+1}. <code>{l}</code>" for i, l in enumerate(alinks))
    await m.answer(text, parse_mode="HTML", disable_web_page_preview=True)

@dp.message(Command("setadwait"))
async def set_ad_wait(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        sec = int(m.text.split()[1])
        if sec < 5: sec = 5
        await db.settings.update_one({"id": "ad_wait"}, {"$set": {"value": sec}}, upsert=True)
        await m.answer(f"✅ ডাউনলোড গেটের অপেক্ষার সময় <b>{sec} সেকেন্ড</b> এ সেট হয়েছে।", parse_mode="HTML")
    except: await m.answer("⚠️ /setadwait 10 (সেকেন্ড লিখুন, সর্বনিন্ম ৫)", parse_mode="HTML")

@dp.message(Command("setwatchwait"))
async def set_watch_wait(m: types.Message):
    """🎬 Watch Now গেটের আলাদা টাইমার (ডিফল্ট ৫ সেকেন্ড) — লগ-চ্যানেল/ব্রডকাস্ট পোস্টের
    Watch Now গেটে ইউজার কত সেকেন্ড অ্যাড পেজে থাকবে। ডাউনলোড গেটের /setadwait থেকে সম্পূর্ণ আলাদা।"""
    if m.from_user.id not in admin_cache: return
    try:
        sec = int(m.text.split()[1])
        if not (5 <= sec <= 120):
            await m.answer("⚠️ ৫ থেকে ১২০ সেকেন্ডের মধ্যে দাও।", parse_mode="HTML"); return
        await db.settings.update_one({"id": "watch_wait"}, {"$set": {"value": sec}}, upsert=True)
        await m.answer(f"✅ Watch Now গেটের অপেক্ষার সময় <b>{sec} সেকেন্ড</b> এ সেট হয়েছে। এখন ব্রডকাস্ট/লগ-চ্যানেল পোস্টের Watch Now গেটে ইউজারকে অ্যাড পেজে অন্তত <b>{sec} সেকেন্ড</b> থাকতে হবে — টাইমার শেষ হলেই অ্যাড পেজে থাকা অবস্থায় ফোন একবার ভাইব্রেট করবে (ফিরে এসে/ফাইল দেওয়ার সময় আর কাঁপবে না)। (ডাউনলোড গেট আগের মতোই — /setadwait)", parse_mode="HTML")
    except: await m.answer("⚠️ /setwatchwait 5 (সেকেন্ড লিখুন, সর্বনিন্ম ৫)", parse_mode="HTML")

@dp.message(Command("setbcastdel"))
async def set_bcast_del(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        hours = int(m.text.split()[1])
        if hours < 0: hours = 0
        await db.settings.update_one({"id": "bcast_del"}, {"$set": {"value": hours}}, upsert=True)
        status_text = "অফ (মেসেজ কখনো অটো-ডিলিট হবে না)" if hours == 0 else f"{hours} ঘণ্টা"
        await m.answer(f"✅ ব্রডকাস্ট মেসেজ অটো-ডিলিট এখন: <b>{status_text}</b>", parse_mode="HTML")
    except: await m.answer("⚠️ /setbcastdel 72 (ঘণ্টা লিখুন, 0 দিলে অফ)", parse_mode="HTML")

@dp.message(Command("settg"))
async def set_tg_link(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        link = m.text.split(" ", 1)[1].strip()
        await db.settings.update_one({"id": "tg_link"}, {"$set": {"url": link}}, upsert=True)
        await m.answer("✅ টেলিগ্রাম চ্যানেল লিংক আপডেট হয়েছে।", parse_mode="HTML")
    except: await m.answer("⚠️ /settg https://t.me/...", parse_mode="HTML")

# ==========================================
# 📝 লগ চ্যানেল ইজি-সেট সিস্টেম
# আপনার লগ চ্যানেল থেকে যেকোনো একটা মেসেজ বটে ফরোয়ার্ড করুন →
# বট চ্যানেলটি ধরে ফেলবে এবং একটা "✅ এই চ্যানেল লগ সেট করুন" বাটন দেখাবে,
# অথবা সেই ফরোয়ার্ড মেসেজে রিপ্লাই দিয়ে /setlogchannel লিখুন — সেট হয়ে যাবে।
# ==========================================
async def apply_log_channel(chat_obj, editor_message):
    """লগ চ্যানেল DB-তে সেভ + গ্লোবাল ভ্যারিয়েবল আপডেট — সাথে সাথে নতুন চ্যানেলে লগ যেতে শুরু করবে।"""
    global LOG_CHANNEL_ID
    LOG_CHANNEL_ID = chat_obj.id
    title = chat_obj.title or ""
    try:
        chat = await bot.get_chat(chat_obj.id)
        title = chat.title or title
        username = f"@{chat.username}" if getattr(chat, "username", None) else ""
    except: username = ""
    await db.settings.update_one({"id": "log_channel"}, {"$set": {"chat_id": chat_obj.id, "title": title}}, upsert=True)
    await editor_message.answer(
        f"✅ <b>লগ চ্যানেল সেট হয়ে গেছে!</b>\n\n"
        f"📺 চ্যানেল: <b>{title or chat_obj.id}</b>\n"
        f"🆔 ID: <code>{chat_obj.id}</code>{(' | ' + username) if username else ''}\n\n"
        f"🧪 টেস্ট করতে লিখুন: /testlog\n"
        f"❌ টেস্ট ফেল করলে বুঝবেন বটকে ওই চ্যানেলে অ্যাডমিন বানাতে হবে।",
        parse_mode="HTML", disable_web_page_preview=True)

@dp.message(Command("setlogchannel"))
async def set_log_channel_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    fwd = m.reply_to_message.forward_from_chat if m.reply_to_message else None
    if not fwd or fwd.type != "channel":
        return await m.answer(
            "⚠️ <b>ফরম্যাট:</b>\n\n"
            "১️⃣ আপনার লগ চ্যানেল থেকে <b>যেকোনো একটা মেসেজ ফরোয়ার্ড</b> করে এই বটে পাঠান\n"
            "২️⃣ সেই ফরোয়ার্ড করা মেসেজে <b>রিপ্লাই</b> দিয়ে <code>/setlogchannel</code> লিখুন\n\n"
            "✅ বাটন দিয়েও করতে পারবেন — ফরোয়ার্ড করলেই বট চ্যানেল ধরে বাটন দেখায়।",
            parse_mode="HTML")
    await apply_log_channel(fwd, m)

# 🤖 অ্যাডমিন টেক্সট মেসেজ ফরোয়ার্ড করলে বট নিজে থেকেই চ্যানেল চিনে বাটন দেখাবে
@dp.message(lambda m: m.chat.type == "private" and m.from_user.id in admin_cache
            and m.text and m.forward_from_chat and m.forward_from_chat.type == "channel")
async def detect_log_channel_forward(m: types.Message):
    ch = m.forward_from_chat
    builder = InlineKeyboardBuilder()
    builder.button(text="✅ এই চ্যানেল লগ সেট করুন", callback_data=f"setlog_{ch.id}")
    await m.answer(
        f"📝 <b>চ্যানেল শনাক্ত হয়েছে!</b>\n\n"
        f"📺 <b>{ch.title or ch.id}</b>\n"
        f"🆔 ID: <code>{ch.id}</code>\n\n"
        f"👇 নিচের বাটনে ক্লিক করে এটিকে লগ চ্যানেল সেট করুন,\n"
        f"অথবা এই ফরোয়ার্ডে রিপ্লাই দিয়ে <code>/setlogchannel</code> লিখুন।",
        reply_markup=builder.as_markup(), parse_mode="HTML")

# ==========================================
# 🔍 অ্যাডমিন মুভি সার্চ: অ্যাডমিও বটে মুভির নাম লিখে সার্চ করতে পারবেন (কোনো সমস্যা নেই)।
# মুভি না পেলে ইউজারদের মতো "রিকোয়েস্ট অ্যাডমিনের কাছে গেল" মেসেজ যাবে না — অ্যাডমিনের
# জন্য আলাদা মেসেজ: "এই মুভিটা নাই, আপনি দয়া করে আপলোড করুন"।
# (StateFilter(None) → FSM আপলোড/ব্রডকাস্ট ফ্লো চলাকালীন এই হ্যান্ডলার কিছুই ধরবে না)
# ==========================================
@dp.message(StateFilter(None), F.text, lambda m: m.chat.type == "private" and m.from_user.id in admin_cache and not (m.text or "").startswith("/"))
async def admin_search_movies(m: types.Message):
    q = (m.text or "").strip()
    if not q: return
    results = await search_movies_smart(q)
    if results:
        # 🔍 অ্যাডমিন সার্চেও একই রেন্ডারার — লেটেস্ট-ফার্স্ট + NEXT/সিমিলার বাটন
        # 🏷️ অ্যাডমিন-সার্চেও সার্চদাতার নাম দেখাবে (দারুণ পছন্দ ... — রিকোয়েস্ট-বটের মতোই)
        caption, markup, best = build_search_reply(results, q, m.from_user.first_name or "Admin")
        sent = None
        try:
            if best.get("photo_id"):
                sent = await bot.send_photo(m.from_user.id, photo=best["photo_id"], caption=caption, parse_mode="HTML", reply_markup=markup)
            else:
                sent = await m.answer(caption, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)
        except Exception:
            try:
                sent = await m.answer(caption, parse_mode="HTML", reply_markup=markup, disable_web_page_preview=True)
            except Exception: pass
        # ⏱ অ্যাডমিন-সার্চ-রিপ্লাইও ১ মিনিটে অটো-ডিলিট
        if sent:
            try:
                await db.auto_delete.insert_one({"chat_id": m.from_user.id, "message_id": sent.message_id, "delete_at": datetime.datetime.utcnow() + datetime.timedelta(seconds=PRIVATE_SEARCH_TTL_SEC)})
            except Exception: pass
            async def _zap_private_admin(chat_id=m.from_user.id, msg_id=sent.message_id):
                await asyncio.sleep(PRIVATE_SEARCH_TTL_SEC)
                try: await bot.delete_message(chat_id, msg_id)
                except Exception: pass
                try: await db.auto_delete.delete_many({"chat_id": chat_id, "message_id": msg_id})
                except Exception: pass
            asyncio.create_task(_zap_private_admin())
        return
    # ❌ অ্যাডমিনের জন্য আলাদা মেসেজ — রিকোয়েস্ট ফরওয়ার্ড হবে না, সরাসরি আপলোড করতে বলা হবে
    await m.answer(
        f"😔 <b>এই মুভিটি ডাটাবেজে নেই!</b>\n\n"
        f"🔍 খোঁজা হয়েছে: <b>«{q[:60]}»</b>\n\n"
        f"📤 আপনি দয়া করে মুভির ফাইল/ভিডিওটি এই চ্যাটে পাঠিয়ে দিন — আপলোড প্রসেস শুরু হয়ে যাবে।",
        parse_mode="HTML")

@dp.callback_query(F.data.startswith("setlog_"))
async def set_log_channel_callback(c: types.CallbackQuery):
    if c.from_user.id not in admin_cache: return
    try:
        chat_id = int(c.data.split("_")[1])
    except:
        return await c.answer("⚠️ চ্যানেল আইডি পড়া যায়নি!", show_alert=True)
    try:
        chat_obj = await bot.get_chat(chat_id)
        await apply_log_channel(chat_obj, c.message)
    except Exception as e:
        await db.settings.update_one({"id": "log_channel"}, {"$set": {"chat_id": chat_id, "title": ""}}, upsert=True)
        global LOG_CHANNEL_ID
        LOG_CHANNEL_ID = chat_id
        await c.message.edit_text(f"✅ লগ চ্যানেল সেট হয়েছে (ID: <code>{chat_id}</code>)।\n\n⚠️ চ্যানেল ইনফো আনা যায়নি: <code>{e}</code>\n\n🧪 টেস্ট করতে /testlog লিখুন।", parse_mode="HTML")
    await c.answer("✅ সেট হয়েছে!")

# 🧪 টেস্ট কমান্ড: বর্তমান লগ চ্যানেলে একটা টেস্ট পোস্ট পাঠায় — চ্যানেলে গিয়ে দেখলেই বোঝা যাবে সব ঠিক আছে কিনা
@dp.message(Command("testlog"))
async def test_log_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    title = ""
    try:
        chat = await bot.get_chat(LOG_CHANNEL_ID)
        title = chat.title or ""
    except: pass
    try:
        await bot.send_message(
            LOG_CHANNEL_ID,
            "🧪 <b>Test Post</b>\n\n✅ লগ চ্যানেল ঠিকমতো কাজ করছে!\n🎬 এই পোস্টটি Movie Box বট অটোমেটিক পাঠিয়েছে।",
            parse_mode="HTML")
        await m.answer(
            f"✅ <b>টেস্ট সফল!</b>\n\n"
            f"📝 বর্তমান লগ চ্যানেল: <b>{title or LOG_CHANNEL_ID}</b> (<code>{LOG_CHANNEL_ID}</code>)\n\n"
            f"👉 এখন আপনার লগ চ্যানেলে গিয়ে দেখুন — সেখানে একটা 🧪 টেস্ট পোস্ট এসেছে।\n"
            f"মুভি আপলোডের পর Log / Broadcast & Log চাপলে পোস্ট এই চ্যানেলেই যাবে।",
            parse_mode="HTML")
    except Exception as e:
        await m.answer(
            f"❌ <b>টেস্ট ফেল হয়েছে!</b>\n\n"
            f"📝 বর্তমান লগ চ্যানেল: <code>{LOG_CHANNEL_ID}</code>\n"
            f"কারণ: <code>{e}</code>\n\n"
            f"🔧 <b>সমাধান:</b>\n"
            f"১️⃣ বটকে লগ চ্যানেলে <b>অ্যাডমিন</b> বানান (Post Messages পারমিশন দিন)\n"
            f"২️⃣ চ্যানেল বদলাতে চাইলে: নতুন চ্যানেল থেকে একটা মেসেজ ফরোয়ার্ড করে তাতে রিপ্লাই দিয়ে /setlogchannel দিন\n"
            f"৩️⃣ আবার /testlog দিয়ে চেক করুন",
            parse_mode="HTML")

@dp.message(Command("delmovie"))
async def del_movie_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        title = m.text.split(" ", 1)[1].strip()
        result = await db.movies.delete_many({"title": title})
        if result.deleted_count > 0: await m.answer(f"✅ '<b>{title}</b>' ডিলিট হয়েছে!", parse_mode="HTML")
        else: await m.answer("⚠️ পাওয়া যায়নি")
    except: await m.answer("⚠️ /delmovie মুভির নাম", parse_mode="HTML")

@dp.message(Command("addvip"))
async def add_vip_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    try:
        args = m.text.split()
        target_uid = int(args[1])
        days = int(args[2]) if len(args) > 2 else 30 
        now = datetime.datetime.utcnow()
        user = await db.users.find_one({"user_id": target_uid})
        if not user: return await m.answer("⚠️ ইউজার নেই।")
        current_vip = user.get("vip_until", now)
        if current_vip < now: current_vip = now
        # 👑 মালিকের ৯ম রাউন্ড: প্ল্যান-দিন হুবহু কোনো VIP-প্ল্যানের সাথে মিললে vip_plan-ও সেট হয় (UI "Active" চিপ)
        await db.users.update_one({"user_id": target_uid}, {"$set": {"vip_until": current_vip + datetime.timedelta(days=days), "vip_plan": str(days) if str(days) in VIP_PLANS else user.get("vip_plan", "")}})
        await m.answer(f"✅ <code>{target_uid}</code> কে {days} দিনের VIP দেওয়া হয়েছে!", parse_mode="HTML")
    except: await m.answer("⚠️ /addvip ID দিন", parse_mode="HTML")

@dp.message(Command("addupcoming"))
async def add_upcoming_start(m: types.Message, state: FSMContext):
    if m.from_user.id not in admin_cache: return
    await state.set_state(AdminStates.waiting_for_upc_photo)
    await m.answer("🌟 আপকামিং মুভির <b>পোস্টার</b> পাঠান।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_upc_photo, F.photo)
async def receive_upc_photo(m: types.Message, state: FSMContext):
    await state.update_data(photo_id=m.photo[-1].file_id)
    await state.set_state(AdminStates.waiting_for_upc_title)
    await m.answer("✅ এবার <b>মুভির নাম</b> লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_upc_title, F.text)
async def receive_upc_title(m: types.Message, state: FSMContext):
    await state.update_data(title=m.text.strip())
    await state.set_state(AdminStates.waiting_for_upc_date)
    await m.answer("✅ এবার <b>রিলিজ তারিখ</b> লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_upc_date, F.text)
async def receive_upc_date(m: types.Message, state: FSMContext):
    data = await state.get_data()
    await state.clear()
    await db.upcoming.insert_one({"title": data["title"], "photo_id": data["photo_id"], "release_date": m.text.strip()})
    await m.answer(f"🌟 <b>{data['title']}</b> আপকামিং লিস্টে যুক্ত হয়েছে!", parse_mode="HTML")

# ==========================================
# 7.4b 🆕 মাল্টি-কোয়ালিটি আপলোড (মালিকের নতুন সিস্টেম) — ব্যাচ-কালেক্ট সিস্টেম:
#   🆕 ফাইল আসার সময় বট চুপচাপ সব নেয় (প্রতিটা ফাইলের পরে কোনো মেসেজ নেই);
#      একসাথে আসা ফাইলগুলোর (অ্যালবাম/ড্র্যাগ-ড্রপ) শেষটার ৬ সেকেন্ড পরে ঠিক একটাই
#      সামারি-মেসেজ যায় — ফাইলগুলোর নিচে (উপরের মেসেজ এডিট হয় না — মালিকের নির্দেশ):
#      "আমি এ পর্যন্ত মোট Nটি ফাইল পেয়েছি — আরো শেয়ার করতে চাইলে করুন,
#       নাহলে পরবর্তীতে যান বাটনে ক্লিক করুন" + 'পরবর্তীতে যান' বাটন।
#   🆕 ছোট→বড় অটো-সর্ট (480p → 720p → 1080p, EP 1 → EP 10) + ডুপ্লিকেট-ডিটেক্ট
#      (একই কোয়ালিটি/এপিসোড আবার দিলে সাথে সাথে "অলরেডি আছে — অন্যটা শেয়ার করুন" বার্তা)।
#   "পরবর্তী" চাপলে আগের মতো ক্যাটাগরি → লগ/ব্রডকাস্ট — সব ফাইল একই টাইটেলে আলাদা ডক হিসেবে
#   জমে; ওয়েব অ্যাপ টাইটেল-গ্রুপ করে ডাউনলোড পপ-আপে সব কোয়ালিটির বাটন আগে থেকেই দেখায়।
# ⚠️ এই হ্যান্ডলারগুলো অবশ্যই receive_movie_file-এর আগে রেজিস্টার হতে হবে —
#   receive_movie_file-এর কোনো state-filter নেই; নতুন ফাইল ওইটা আগে ধরে নিলে
#   "অন্য প্রসেসে আটকে আছেন" ওয়ার্নিং দেখিয়ে লুপ কাজ করত না।
# ==========================================
@dp.message(AdminStates.waiting_for_more_file, F.content_type.in_({'video', 'document'}))
async def receive_more_file(m: types.Message, state: FSMContext):
    # 🆕 সব কালেকশন-লজিক এখন একটাই শেয়ার্ড ফাংশনে (_collect_more_file) — মুভি/সিরিজ দুই মোডেই
    #    একটাই স্ট্যাটাস-মেসেজ আপডেট হয়, 'পরবর্তী' প্রম্পট একবারই, ডুপ্লিকেট-ডিটেক্ট + অটো-সর্টসহ।
    await _collect_more_file(m, state)

@dp.message(AdminStates.waiting_for_more_file)
async def fallback_more_file(m: types.Message):
    await m.answer("⚠️ শুধুমাত্র <b>ভিডিও/ডকুমেন্ট ফাইল</b> পাঠান। বাতিল করতে /cancel লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_more_quality, F.text)
async def receive_more_quality(m: types.Message, state: FSMContext):
    # 🛟 ম্যানুয়াল-ফলব্যাক: অটো-ডিটেক্ট না হওয়া ফাইলের কোয়ালিটি/এপিসোড টেক্সটে নেওয়া হয় —
    # 🆕 লেখা হয়ে গেলে আবার এক-মেসেজ কালেক্ট-লুপে ফিরে যায় (বারবার বাটন আর আসে না)।
    q = m.text.strip()
    async with _collect_lock(_collect_key(m)):
        data = await state.get_data()
        files = data.get("files") or []
        ntype = data.get("ntype") or "movie"
        if files: files[-1]["quality"] = q
        files = _sorted_upload_files(files)
        await state.update_data(files=files, quality=q)
        await state.set_state(AdminStates.waiting_for_more_files_auto)
        # 🆕 আবার ব্যাচ-ডিবাউন্সে ফিরে যায় — ব্যাচ শেষ হলে ফাইলের নিচে একটাই সামারি যাবে
        _schedule_batch_summary(m.chat.id, m.from_user.id, len(files))

@dp.message(AdminStates.waiting_for_more_quality)
async def fallback_more_quality(m: types.Message):
    await m.answer("⚠️ দয়া করে <b>কোয়ালিটি/এপিসোড (টেক্সট)</b> লিখুন। অথবা /cancel লিখুন।", parse_mode="HTML")

# ==========================================
# 7.5 Single Movie Upload
# ==========================================
# 🛡️ StateFilter(None) আবশ্যক: এই হ্যান্ডলার শুধু ফ্রেশ-আপলোড শুরু করবে (কোনো প্রসেসে
# না থাকা অবস্থায়)। আগে এখানে state-ফিল্টার ছিল না — ফলে অ্যাডমিন যেকোনো ধাপে/ব্রডকাস্টে
# (এমনকি /cast-এর পোস্ট হিসেবে!) ভিডিও/ফাইল পাঠালে এই হ্যান্ডলারই আগে ধরে নিয়ে
# "অন্য প্রসেসে আটকে আছেন" ওয়ার্নিং দিত → ব্রডকাস্টের পোস্ট "রেসপন্স না করা"র মূল কারণ ছিল এটাই।
# ==========================================
# 7.5a 🆕 অটো-ডিটেকশন হেল্পার (মালিকের নতুন আপলোড-সিস্টেম):
#   ফাইলের ক্যাপশন/ফাইলনাম থেকে কোয়ালিটি (480p/720p/1080p/2K/4K) আর এপিসোড-নম্বর
#   অটোমেটিক বের করে — আর হাতে লিখতে হয় না।
# ==========================================
_QUALITY_RE = re.compile(r'\b(2160|1440|1080|720|480|360|240)\s*p\b', re.I)
_EP_RE = re.compile(r'(?:\bEP|\bAP|\bEpisode|এপি)\s*[._\-#]?\s*0*(\d{1,4})', re.I)

def _upload_texts(m: types.Message) -> str:
    parts = []
    if getattr(m, "caption", None): parts.append(str(m.caption))
    if m.document is not None and getattr(m.document, "file_name", None): parts.append(str(m.document.file_name))
    return " ".join(parts)

def _detect_quality_from(m: types.Message):
    """ফাইলনাম/ক্যাপশন থেকে কোয়ালিটি — 'Peddi.2026.480p...' → '480p'; 4K/2K-ও ধরে।"""
    text = _upload_texts(m)
    if not text: return None
    mq = _QUALITY_RE.search(text)
    if mq: return mq.group(1) + 'p'
    if re.search(r'\b4K\b|\bUHD\b', text, re.I): return '2160p (4K)'
    if re.search(r'\b2K\b', text, re.I): return '1440p (2K)'
    return None

def _detect_ep_from(m: types.Message):
    """ফাইলনাম/ক্যাপশন থেকে এপিসোড-নম্বর — 'Drug...EP01' → 1 (S01-কে এপিসোড ভাবে না)।"""
    text = _upload_texts(m)
    if not text: return None
    me = _EP_RE.search(text)
    try: return int(me.group(1)) if me else None
    except Exception: return None

def _ep_range_label(files):
    """files-লিস্টের quality-গুলোর মধ্যে 'EP 3', 'EP 4'... থাকলে রেঞ্জ — 'EP 3-12'।"""
    eps = []
    for f in files or []:
        mm = _EP_RE.search(str(f.get("quality") or ""))
        if mm:
            try: eps.append(int(mm.group(1)))
            except Exception: pass
    if not eps: return None
    eps.sort()
    return f"EP {eps[0]}-{eps[-1]}" if eps[-1] > eps[0] else f"EP {eps[0]}"

# ==========================================
# 🆕 ফাইল-কালেক্ট সিস্টেম (মালিকের নির্দেশ: "সব ফাইল শেয়ার করার পর একবারই 'পরবর্তী' আসবে, ২-৩ বার না"):
#   ১) একটাই স্ট্যাটাস-মেসেজ — প্রথম ফাইলের পর তৈরি হয়, প্রতিটা নতুন ফাইলে ওই একই মেসেজ এডিট হয়
#      (কাউন্ট + সাজানো লিস্ট আপডেট হয়); 'পরবর্তীতে যান' বাটন শুধু এই এক মেসেজেই থাকে।
#   ২) ছোট→বড় অটো-সর্ট: মুভি হলে 480p → 720p → 1080p, সিরিজ হলে EP 1 → EP 2 → EP 10 —
#      উল্টা-পাল্টা শেয়ার করলেও বট নিজে ডিটেক্ট করে ক্রমে সাজিয়ে নেয় (DB-তেও সাজানো ক্রমেই জমে)।
#   ৩) ডুপ্লিকেট-ডিটেক্ট: একই কোয়ালিটি/একই এপিসোড আবার দিলে ফাইলটা নেয় না —
#      "অলরেডি এই ফাইলটা আছে, দয়া করে অন্যটা শেয়ার করুন" বার্তা দেয়।
#   ৪) অ্যালবাম/একসাথে ৯-১০টা ফাইল ড্রপ করলেও ঠিকঠাক নেয় — asyncio.Lock দিয়ে
#      কনকারেন্ট আপডেটের রেস আটকানো (aiogram প্রতিটা আপডেট আলাদা টাস্কে চালায়)।
# ==========================================
_collect_locks = {}  # (chat_id, user_id) -> asyncio.Lock — একই অ্যাডমিনের অ্যালবাম-আপডেটগুলো সিরিয়াল করতে

def _ep_num_of(tok):
    """'EP 5' / 'EP05' / 'ep-5' থেকে এপিসোড-নম্বর (int), না পেলে None।"""
    mm = _EP_RE.search(str(tok or ""))
    try: return int(mm.group(1)) if mm else None
    except Exception: return None

def _sorted_upload_files(files):
    """🆕 ছোট→বড় ক্রমে সাজানো: 480p → 720p → 1080p, EP 1 → EP 2 → EP 10;
    নম্বর-ছাড়া লেবেল (HD ইত্যাদি) সবার শেষে, ঢোকার ক্রমেই। শুধু দেখার ক্রম নয় —
    state-এর files-লিস্টই সাজানো রাখা হয়, তাই DB-ইনসার্ট ও সব লিস্টে ক্রম ঠিক থাকে।"""
    def _key(f):
        s = str(f.get("quality") or "")
        nums = re.findall(r"\d+", s)
        return (0, int(nums[0]), s) if nums else (1, 0, s)
    try: return sorted(list(files or []), key=_key)
    except Exception: return list(files or [])

def _collect_key(m: types.Message):
    return (m.chat.id, m.from_user.id)

def _collect_lock(key):
    if key not in _collect_locks: _collect_locks[key] = asyncio.Lock()
    return _collect_locks[key]

def _dup_warning_text(ntype, label):
    """🆕 ডুপ্লিকেট ফাইলের বার্তা — মালিকের ভাষায়: 'অলরেডি এই ফাইলটা আছে, অন্যটা শেয়ার করেন'।"""
    if ntype == "series":
        return (f"⚠️ <b>ডুপ্লিকেট ফাইল!</b>\n"
                f"📁 <b>{label}</b> — এই এপিসোডটা আমাদের কাছে <b>অলরেডি আছে</b> ✅\n"
                f"আপনি দয়া করে <b>অন্য এপিসোডের ফাইল</b> শেয়ার করুন।")
    return (f"⚠️ <b>ডুপ্লিকেট ফাইল!</b>\n"
            f"📁 <b>Download {label}</b> — এই কোয়ালিটির ফাইল আমাদের কাছে <b>অলরেডি আছে</b> ✅\n"
            f"আপনি দয়া করে <b>অন্য কোয়ালিটি/অন্য ফাইল</b> শেয়ার করুন।")

def _is_dup_file(files, ntype, label):
    """একই কোয়ালিটি/একই এপিসোড আগে থাকলে True — EP হলে নম্বর-ভিত্তিক মিল (EP 5 = EP05), নাহলে নাম-ভিত্তিক।"""
    label = str(label or "").strip()
    if not label: return False
    ep_new = _ep_num_of(label)
    for f in files or []:
        q = str(f.get("quality") or "").strip()
        if not q: continue
        if ep_new is not None:
            if _ep_num_of(q) == ep_new: return True
        elif q.lower() == label.lower(): return True
    return False

def _collect_text(files, ntype):
    """🆕 ব্যাচ-শেষের সামারি — ফাইলগুলোর নিচে নতুন মেসেজ হিসেবে যায় (মালিকের নির্দেশ:
    "আমি এ পর্যন্ত ৬টা ফাইল পেয়েছি — আরো শেয়ার করতে চাইলে করুন, নাহলে পরবর্তীতে ক্লিক করুন")।"""
    files = _sorted_upload_files(files)
    labels_list = [str(f.get("quality") or "?") for f in files]
    # খুব বড় লিস্টে টেলিগ্রাম-লিমিট ঠেকাতে প্রথম ২০টা দেখানো হয়, বাকিটা কাউন্টসহ
    if len(labels_list) > 20:
        labels_list = labels_list[:20] + [f"… (+{len(labels_list) - 20}টি আরও)"]
    if ntype == "series":
        rng = _ep_range_label(files)
        t = f"📺 <b>আমি এ পর্যন্ত মোট {len(files)}টি এপিসোড ফাইল পেয়েছি</b> ✅\n"
        if rng: t += f"📈 এপিসোড-রেঞ্জ: <b>{rng}</b>\n"
        t += f"📋 ক্রম (ছোট→বড়): <b>{' • '.join(labels_list)}</b>\n\n"
        t += ("🤔 <b>আপনি কি আরও এপিসোড শেয়ার করতে চান?</b> চাইলে একসাথে যত খুশি পাঠাতে পারেন —\n"
              "আর সব ফাইল শেষ হলে নিচের <b>পরবর্তীতে যান</b> বাটনে ক্লিক করুন 👇")
    else:
        labels = " • ".join("Download " + lb for lb in labels_list)
        t = (f"📥 <b>আমি এ পর্যন্ত মোট {len(files)}টি ফাইল পেয়েছি</b> ✅\n"
             f"📋 বর্তমান কোয়ালিটি লিস্ট (ছোট→বড়): <b>{labels}</b>\n\n"
             "🤔 <b>আপনি কি আরও কোয়ালিটি ফাইল শেয়ার করতে চান?</b> চাইলে একসাথে যত খুশি পাঠাতে পারেন —\n"
             "আর সব ফাইল শেষ হলে নিচের <b>পরবর্তীতে যান</b> বাটনে ক্লিক করুন 👇")
    return t

def _collect_kb(ntype="movie"):
    """কালেক্ট-প্রম্পটের কিবোর্ড: '➡️ পরবর্তীতে যান' সবসময়; সিরিজ-মোডে '🎞 কম্বাইন্ড ফাইল যোগ করুন'
    বাটনও থাকে — আলাদা এপিসোডের পাশাপাশি 'EP 121-128 Combo'-জাতীয় ফাইল একই সেশনে যোগ করা যায়
    (মালিকের নির্দেশ — ওয়েব অ্যাপে এপিসোড আর কম্বাইন্ড পাশাপাশি দেখায়)।"""
    builder = InlineKeyboardBuilder()
    builder.button(text="➡️ পরবর্তীতে যান", callback_data="more_files_done")
    if ntype == "series":
        builder.button(text="🎞 কম্বাইন্ড ফাইল যোগ করুন", callback_data="add_combined")
    builder.adjust(1)
    return builder.as_markup()

def _combined_kb():
    """🎞 কম্বাইন্ড মোডের প্রম্পট-কিবোর্ড: আরো ফাইল শেয়ার করা যায় (শুধু ফাইল ছুড়ে দিলেই হয়),
    সব শেষ হলে 'পরবর্তীতে যান'।"""
    builder = InlineKeyboardBuilder()
    builder.button(text="➡️ পরবর্তীতে যান", callback_data="combined_done")
    builder.button(text="❌ বাতিল করুন", callback_data="ntype_cancel")
    builder.adjust(1)
    return builder.as_markup()

# 🆕 ব্যাচ-ডিবাউন্স: একসাথে (অ্যালবাম/ড্র্যাগ-ড্রপ) আসা ফাইলগুলোর শেষটার পর এই সেকেন্ড
# কোনো নতুন ফাইল না এলে ঠিক একটাই সামারি-মেসেজ যায় — এবং সেটা যায় ফাইলগুলোর
# নিচে (নতুন মেসেজ), উপরের পুরনো মেসেজ এডিট হয় না (মালিকের নির্দেশ)।
_UPLOAD_BATCH_QUIET_SEC = 6
_batch_timers = {}  # (chat_id, user_id) -> asyncio.Task

def _cancel_batch_timer(key):
    t = _batch_timers.pop(key, None)
    if t: t.cancel()

def _schedule_batch_summary(chat_id, user_id, expect_count):
    _cancel_batch_timer((chat_id, user_id))
    _batch_timers[(chat_id, user_id)] = asyncio.create_task(
        _batch_summary_task(chat_id, user_id, expect_count))

async def _batch_summary_task(chat_id, user_id, expect_count):
    try:
        await asyncio.sleep(_UPLOAD_BATCH_QUIET_SEC)
    except asyncio.CancelledError:
        return
    async with _collect_lock((chat_id, user_id)):
        _batch_timers.pop((chat_id, user_id), None)
        # বট-রিস্টার্ট-সেফ: FSM-কনটেক্সট স্টোরেজ থেকেই নতুন করে বানানো হয়
        ctx = FSMContext(storage=dp.storage, key=StorageKey(chat_id=chat_id, user_id=user_id, bot_id=bot.id))
        st = await ctx.get_state()
        if st not in ("AdminStates:waiting_for_more_files_auto", "AdminStates:waiting_for_more_file"):
            return  # সেশন শেষ/বাতিল — আর কিছু করার নেই
        data = await ctx.get_data()
        files = data.get("files") or []
        if not files or len(files) != expect_count:
            return  # মাঝে আরও ফাইল এসেছে — নতুন টাইমারই সামারি দেবে
        if any(not f.get("quality") for f in files):
            return  # ম্যানুয়াল-কোয়ালিটি পেন্ডিং — আগে সেটা শেষ হোক
        ntype = data.get("ntype") or "movie"
        files = _sorted_upload_files(files)
        await ctx.update_data(files=files)
        # 🆕 সামারি ফাইলগুলোর নিচে নতুন মেসেজ হিসেবে যায় — 'পরবর্তী' + (সিরিজে) 'কম্বাইন্ড ফাইল' বাটন এই এক মেসেজেই
        await bot.send_message(chat_id, _collect_text(files, ntype), reply_markup=_collect_kb(ntype), parse_mode="HTML")

async def _collect_more_file(m: types.Message, state: FSMContext):
    """🆕 মুভি-মোড: কোয়ালিটি অটো-ডিটেক্ট → চুপচাপ কালেক্ট; সিরিজ-মোড: EP-নম্বর অটো-ডিটেক্ট → চুপচাপ কালেক্ট।
    প্রতিটা ফাইলের পরে আর কোনো মেসেজ আসে না — ব্যাচ (একসাথে আসা ফাইলগুলো) শেষ হলে ৬ সেকেন্ড পরে
    একটাই সামারি যায় ফাইলগুলোর নিচে ("আমি এ পর্যন্ত Nটি ফাইল পেয়েছি — আরো শেয়ার করুন নাহলে পরবর্তীতে যান")।
    ডুপ্লিকেট হলে সাথে সাথে ওয়ার্নিং। ডিটেক্ট না হলে ম্যানুয়াল-কোয়ালিটি ধাপে যায়। অ্যালবাম-সেফ (Lock)।"""
    key = _collect_key(m)
    async with _collect_lock(key):
        data = await state.get_data()
        ntype = data.get("ntype") or "movie"
        files = data.get("files") or []
        fid = m.video.file_id if m.video else m.document.file_id
        ftype = "video" if m.video else "document"
        label = None
        if ntype == "series":
            ep_auto = _detect_ep_from(m)
            q_auto = None if ep_auto else _detect_quality_from(m)
            label = (f"EP {ep_auto}" if ep_auto else q_auto)
        else:
            label = _detect_quality_from(m)
        if not label:
            # ডিটেক্ট হয়নি → ম্যানুয়াল: ফাইল রেখে কোয়ালিটি/এপিসোড টেক্সট চাওয়া হয়
            # (পেন্ডিং ব্যাচ-টাইমার বাতিল — কোয়ালিটি লেখা হলে আবার শিডিউল হবে)
            _cancel_batch_timer(key)
            files.append({"file_id": fid, "file_type": ftype, "quality": None})
            await state.update_data(files=files, file_id=fid, file_type=ftype)
            await state.set_state(AdminStates.waiting_for_more_quality)
            want = "এপিসোড নম্বর" if ntype == "series" else "কোয়ালিটি"
            await m.answer(
                f"✅ ফাইল পেয়েছি — এখন মোট <b>{len(files)}টি</b>। ⚠️ ফাইলের নামে/ক্যাপশনে {want} পাইনি —\n"
                f"এই ফাইলের <b>{want}</b> টেক্সট লিখুন{' (যেমন: EP 6)' if ntype == 'series' else ' (যেমন: 720p)'}।",
                parse_mode="HTML")
            return
        if _is_dup_file(files, ntype, label):
            # 🆕 ডুপ্লিকেট: ফাইলটা নেওয়া হবে না — সাথে সাথে জানানো হয় (কাউন্ট অপরিবর্তিত)
            await m.answer(_dup_warning_text(ntype, label), parse_mode="HTML")
            return
        files.append({"file_id": fid, "file_type": ftype, "quality": label})
        files = _sorted_upload_files(files)
        await state.update_data(files=files, file_id=fid, file_type=ftype)
        await state.set_state(AdminStates.waiting_for_more_files_auto)
        # 🆕 কোনো মেসেজ পাঠানো হয় না — ব্যাচ শেষ হলে (৬ সেকেন্ড শান্তি) ফাইলের নিচে একটাই সামারি যাবে
        _schedule_batch_summary(m.chat.id, m.from_user.id, len(files))

def _ntype_kb():
    """🎬 ফাইল পাওয়ার পরের ধাপ: এটা মুভি নাকি ওয়েব সিরিজ? (মালিকের নতুন সিস্টেম)
    🆕 'নতুন' শব্দটা বাদ — মালিকের নির্দেশ: শুধু 'মুভি (Movie)' আর 'ওয়েব সিরিজ (Series)' থাকবে।"""
    builder = InlineKeyboardBuilder()
    builder.button(text="🎬 মুভি (Movie)", callback_data="ntype_movie")
    builder.button(text="📺 ওয়েব সিরিজ (Series)", callback_data="ntype_series")
    builder.button(text="❌ বাতিল করুন", callback_data="ntype_cancel")
    builder.adjust(1)
    return builder.as_markup()

def _cats_kb(selected_cats):
    """📂 ক্যাটাগরি মাল্টি-সিলেক্ট কিবোর্ড — মুভি-মোডের প্রথম ধাপ + আগের সিরিজ-ফ্লো দুটোতেই ব্যবহার হয়।"""
    builder = InlineKeyboardBuilder()
    for i, ct in enumerate(CATEGORIES):
        prefix = "✅ " if ct in selected_cats else ""
        builder.button(text=f"{prefix}{ct}", callback_data=f"selcat_{i}")
    builder.button(text="✅ Done", callback_data="cats_done")
    builder.adjust(3)
    return builder.as_markup()

@dp.message(StateFilter(None), F.content_type.in_({'video', 'document'}), lambda m: m.from_user.id in admin_cache)
async def receive_movie_file(m: types.Message, state: FSMContext):
    fid = m.video.file_id if m.video else m.document.file_id
    ftype = "video" if m.video else "document"
    # 🆕 এপিসোডও অটো-ডিটেক্ট হবে (সিরিজের প্রথম ফাইল 'Drug EP01' দিলেও নতুন ফ্লো চালু হবে — মালিকের নির্দেশ)
    ep_auto = _detect_ep_from(m)
    q_auto = None if ep_auto else _detect_quality_from(m)  # EP থাকলে সেটাই প্রাধান্য পাবে
    detected = f"EP {ep_auto}" if ep_auto else q_auto
    det_line = (f"🎯 <b>অটো-ডিটেক্টেড এপিসোড:</b> <b>EP {ep_auto}</b>" if ep_auto
                else f"🎯 <b>অটো-ডিটেক্টেড কোয়ালিটি:</b> <b>{q_auto}</b>")
    files = [{"file_id": fid, "file_type": ftype, "quality": detected}]
    await state.update_data(file_id=fid, file_type=ftype, categories=[], files=files, ntype=None)
    if detected:
        # 🆕 নতুন ফ্লো: কোয়ালিটি/এপিসোড অটো-ডিটেক্ট হয়েছে → জিজ্ঞেস "মুভি নাকি ওয়েব সিরিজ?"
        await state.set_state(AdminStates.waiting_for_ntype)
        await m.answer(
            f"✅ ফাইল পাওয়া গেছে!\n{det_line} (ফাইলের নাম/ক্যাপশন থেকে)\n\n"
            "❓ এগুলো কি <b>মুভি</b> নাকি <b>ওয়েব সিরিজ</b>?",
            reply_markup=_ntype_kb(), parse_mode="HTML")
    else:
        # 🛟 ফলব্যাক: ফাইলের নামে কোয়ালিটি পাওয়া না গেলে আগের ম্যানুয়াল-ফ্লো (পোস্টার → নাম → কোয়ালিটি লিখুন)
        await state.set_state(AdminStates.waiting_for_photo)
        await m.answer("✅ ফাইল পেয়েছি! (⚠️ ফাইলের নামে/ক্যাপশনে কোয়ালিটি পাইনি — পরে ম্যানুয়াল লিখতে হবে)\n\nএবার মুভির <b>পোস্টার/ছবি</b> পাঠান (পোস্টার ছাড়া আপলোড করতে চাইলে <b>/skip</b> লিখুন)।", parse_mode="HTML")

# 🆕 একসাথে অ্যালবাম/একাধিক ফাইল ছেড়ে দিলে প্রথম ফাইলটাই ফ্লো শুরু করে; বাকিগুলো (ntype-ধাপে
# আসলে) বাফার হয়ে যায় — ntype বেছে নেওয়ার পর সবগুলো একসাথে কালেক্ট হয়ে থাকবে (কিছু হারাবে না)।
@dp.message(AdminStates.waiting_for_ntype, F.content_type.in_({'video', 'document'}), lambda m: m.from_user.id in admin_cache)
async def buffer_files_at_ntype(m: types.Message, state: FSMContext):
    async with _collect_lock(_collect_key(m)):
        data = await state.get_data()
        files = data.get("files") or []
        fid = m.video.file_id if m.video else m.document.file_id
        ftype = "video" if m.video else "document"
        ep_auto = _detect_ep_from(m)
        label = f"EP {ep_auto}" if ep_auto else _detect_quality_from(m)
        if not label:
            await m.answer("⚠️ ফাইলের নামে/ক্যাপশনে কোয়ালিটি বা এপিসোড নম্বর পাইনি — আগে <b>মুভি/ওয়েব সিরিজ</b> বেছে নিন, পরে এই ফাইলটা আবার দিলে ম্যানুয়ালি লেখার সুযোগ পাবেন।", parse_mode="HTML")
            return
        if _is_dup_file(files, None, label):
            await m.answer(_dup_warning_text("series" if _ep_num_of(label) else "movie", label), parse_mode="HTML")
            return
        files.append({"file_id": fid, "file_type": ftype, "quality": label})
        files = _sorted_upload_files(files)
        await state.update_data(files=files)
        await m.answer(
            f"✅ ফাইল বাফার হলো ({label}) — এখন বাফারে মোট <b>{len(files)}টি</b>।\n"
            "👉 আগে উপরের মেসেজ থেকে <b>মুভি / ওয়েব সিরিজ</b> বেছে নিন, বাকি ফাইল থাকলে এখনই একসাথে পাঠাতে পারেন।",
            parse_mode="HTML")

# 🆕 মুভি/সিরিজ-চয়েসের বাটনগুলো
@dp.callback_query(AdminStates.waiting_for_ntype, F.data == "ntype_movie")
async def ntype_movie_cb(c: types.CallbackQuery, state: FSMContext):
    # 🎬 মুভি-মোড: ক্যাটাগরি-ধাপ এখন সবার সামনে (আগে শেষে আসত) → থাম্বনেল → নাম → আরও ফাইল
    await state.update_data(ntype="movie")
    await state.set_state(AdminStates.waiting_for_cats)
    await safe_edit(c, "✅ ঠিক আছে — <b>মুভি</b>!\n\n📂 এই কনটেন্টের <b>Category সিলেক্ট</b> করুন (একাধিক ক্যাটাগরি হলে সবগুলো বসান):", reply_markup=_cats_kb([]), alert="📂 ক্যাটাগরি ধাপ")

@dp.callback_query(AdminStates.waiting_for_ntype, F.data == "ntype_series")
async def ntype_series_cb(c: types.CallbackQuery, state: FSMContext):
    # 📺 ওয়েব-সিরিজ-মোড — 🆕 এখন মুভি-মোডের হুবহু একই ধাপ: ক্যাটাগরি → পোস্টার → নাম →
    # বাকি এপিসোড (EP-নম্বর অটো-ডিটেক্ট, ক্রমে সাজানো) → "পরবর্তীতে যান" (মালিকের নির্দেশ:
    # "মুভির মতন সেম আগে সিস্টেমে সবকিছু নিবে — থাম্বনেল-থাম্বনেল যা আছে")
    await state.update_data(ntype="series")
    await state.set_state(AdminStates.waiting_for_cats)
    await safe_edit(c, "✅ ঠিক আছে — <b>ওয়েব সিরিজ</b>!\n\n📂 এই কনটেন্টের <b>Category সিলেক্ট</b> করুন (একাধিক ক্যাটাগরি হলে সবগুলো বসান):", reply_markup=_cats_kb([]), alert="📂 ক্যাটাগরি ধাপ")

# 🆕 'বাতিল করুন' বাটন এখন ntype + কম্বাইন্ড-বাছাই + কম্বাইন্ড-মোড — সব ধাপ থেকেই কাজ করে
@dp.callback_query(StateFilter(AdminStates.waiting_for_ntype, AdminStates.waiting_for_combine_choice, AdminStates.waiting_for_combined_file, AdminStates.waiting_for_combined_label), F.data == "ntype_cancel")
async def ntype_cancel_cb(c: types.CallbackQuery, state: FSMContext):
    # 🆕 কম্বাইন্ড-মোড থেকে বাতিল করলে পেন্ডিং ব্যাচ-টাইমারও বাতিল
    if c.message: _cancel_batch_timer((c.message.chat.id, c.from_user.id))
    await state.clear()
    await safe_edit(c, "🚫 আপলোড বাতিল হয়েছে। নতুন আপলোড শুরু করতে শুধু ফাইলটা আবার শেয়ার করুন।", alert="🚫 বাতিল")

@dp.message(AdminStates.waiting_for_photo, F.photo)
async def receive_movie_photo(m: types.Message, state: FSMContext):
    await state.update_data(photo_id=m.photo[-1].file_id)
    await state.set_state(AdminStates.waiting_for_title)
    await m.answer("✅ এবার <b>মুভি/সিরিজের নাম</b> লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_photo, Command("skip"))
async def skip_movie_photo(m: types.Message, state: FSMContext):
    # 🆗 পোস্টার ঐচ্ছিক: /skip দিলে ছবি ছাড়াই পরের ধাপে যাওয়া যায়
    # (পোস্টার না থাকলে লগ চ্যানেলে/ব্রডকাস্টে ছবির বদলে টেক্সট পোস্ট যাবে)
    await state.update_data(photo_id=None)
    await state.set_state(AdminStates.waiting_for_title)
    await m.answer("✅ পোস্টার ছাড়াই এগোনো হচ্ছে। এবার <b>মুভি/সিরিজের নাম</b> লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_photo)
async def fallback_photo(m: types.Message):
    await m.answer("⚠️ পোস্টার হিসেবে শুধুমাত্র <b>ছবি (Photo)</b> পাঠান, অথবা <b>/skip</b> লিখে পোস্টার ছাড়া এগিয়ে যান। বাতিল করতে /cancel লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_title, F.text)
async def receive_movie_title(m: types.Message, state: FSMContext):
    data = await state.get_data()
    if data.get("ntype") == "movie":
        # 🆕 মুভি-মোড: নাম দিলেই এন্ট্রি তৈরি — আর ম্যানুয়াল কোয়ালিটি লিখতে হয় না (অটো-ডিটেক্ট হয়ে গেছে)।
        # 🆕 এটাই প্রথম প্রম্পট (বাটনসহ); পরে প্রতি ব্যাচ শেষ হলে ফাইলগুলোর নিচে নতুন সামারি-মেসেজ আসে।
        await state.update_data(title=m.text.strip())
        await state.set_state(AdminStates.waiting_for_more_files_auto)
        files = data.get("files") or []
        if not files or not files[0].get("quality"):
            # 🛟 প্রথম ফাইলের কোয়ালিটি অটো-ডিটেক্ট হয়নি — আগে সেটা টেক্সটে নিই, তারপর কালেক্ট-লুপ
            await state.set_state(AdminStates.waiting_for_more_quality)
            await m.answer(
                f"✅ <b>{m.text.strip()}</b> সেভ হয়েছে!\n\n"
                "⚠️ প্রথম ফাইলের নামে/ক্যাপশনে কোয়ালিটি পাইনি — এই ফাইলের <b>কোয়ালিটি</b> টেক্সট লিখুন (যেমন: 480p)।",
                parse_mode="HTML")
            return
        files = _sorted_upload_files(files)
        await state.update_data(files=files)
        quals = " • ".join("Download " + str(f.get("quality") or "?") for f in files)
        await m.answer(
            f"✅ <b>{m.text.strip()}</b> সেভ হয়েছে!\n"
            f"🗃️ লিঙ্ক হয়েছে ({len(files)}টি): <b>{quals}</b>\n\n"
            "📥 <b>আরও কোয়ালিটি ফাইল থাকলে একসাথে শেয়ার করুন</b> — ফাইলের নামে/ক্যাপশনে কোয়ালিটি (যেমন 720p, 1080p) থাকলে অটোমেটিক লিঙ্ক হবে, আর প্রতি ব্যাচ শেষ হলে আমি ফাইলগুলোর নিচে মোট কাউন্ট দিয়ে জানিয়ে দেব।\n"
            "✅ সব ফাইল দেওয়া শেষ হলে নিচের <b>পরবর্তীতে যান</b> বাটনে চাপুন।",
            reply_markup=_collect_kb(), parse_mode="HTML")
        return
    if data.get("ntype") == "series" and (data.get("files") or [{}])[0].get("quality"):
        # 🆕 ওয়েব-সিরিজ-মোড (অটো-ডিটেক্ট): মুভির মতোই সিস্টেম — প্রথম ফাইল (EP01) আগেই নেওয়া হয়েছে;
        #    এখন বাকি এপিসোডগুলো একসাথে শেয়ার করলে বট নিজেই EP-নম্বর ধরে ক্রমে সাজাবে।
        await state.update_data(title=m.text.strip())
        await state.set_state(AdminStates.waiting_for_more_files_auto)
        files = _sorted_upload_files(data.get("files") or [])
        await state.update_data(files=files)
        rng = _ep_range_label(files)
        rng_line = f"\n📈 এপিসোড-রেঞ্জ: <b>{rng}</b>" if rng else ""
        first_q = str(files[0].get("quality") or "?")
        await m.answer(
            f"✅ <b>{m.text.strip()}</b> সেভ হয়েছে!\n"
            f"✅ লিঙ্ক হয়েছে: <b>{first_q}</b> — এখন মোট <b>{len(files)}টি</b> ফাইল{rng_line}\n\n"
            "📺 <b>আপনি আরো ইপি শেয়ার করলে শেয়ার করতে পারেন</b> — একসাথে ৯-১০টা বা যত খুশি এপিসোড ফাইল সিলেক্ট করে ছেড়ে দিন, আমি সব নিয়ে নেব এবং প্রতি ব্যাচ শেষ হলে ফাইলগুলোর নিচে মোট কাউন্ট দিয়ে জানিয়ে দেব।\n"
            "🔢 প্রতিটা ফাইলের <b>EP-নম্বর অটো-ডিটেক্ট</b> হবে এবং উল্টা-পাল্টা দিলেও আমি নিজে থেকেই <b>EP 1 → EP 10</b> ক্রমে সাজিয়ে রাখব।\n"
            "🔁 একই এপিসোড আবার শেয়ার করলে <b>ডুপ্লিকেট</b> জানিয়ে দেব।\n"
            "✅ সব এপিসোড শেষ হলে নিচের <b>পরবর্তীতে যান</b> বাটনে চাপুন (আর চাইলে '🎞 কম্বাইন্ড ফাইল যোগ করুন' — পুরো সিজন একটা ভিডিওতে থাকলে সেটাও এখানেই যোগ করা যাবে)।",
            reply_markup=_collect_kb("series"), parse_mode="HTML")
        return
    # 📺 ওয়েব-সিরিজ-মোড / ফলব্যাক: আগের সিস্টেম — ম্যানুয়াল কোয়ালিটি/এপিসোড-ধাপ
    await state.update_data(title=m.text.strip())
    await state.set_state(AdminStates.waiting_for_quality)
    await m.answer("✅ এবার <b>এপিসোড বা কোয়ালিটি</b> লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_title)
async def fallback_title(m: types.Message):
    await m.answer("⚠️ দয়া করে <b>মুভির নাম (টেক্সট)</b> লিখুন। অথবা /cancel লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_quality, F.text)
async def receive_movie_quality(m: types.Message, state: FSMContext):
    # 🆕 মাল্টি-কোয়ালিটি: প্রথম ফাইল+কোয়ালিটি files-লিস্টে বসে, তারপর বাটন —
    # "আরও কোয়ালিটি যোগ করুন" (নতুন ফাইল) অথবা "পরবর্তী" (সালের ধাপে)।
    q = m.text.strip()
    data = await state.get_data()
    files = [{"file_id": data["file_id"], "file_type": data["file_type"], "quality": q}]
    await state.update_data(files=files, quality=q)
    builder = InlineKeyboardBuilder()
    builder.button(text="➕ আরও কোয়ালিটি/এপিসোড যোগ করুন", callback_data="more_quality")
    builder.button(text="➡️ পরবর্তী", callback_data="quality_done")
    builder.adjust(1)
    await m.answer(
        f"✅ যোগ হয়েছে: <b>{q}</b>\n\nআপনি কি <b>আরও কোয়ালিটি/এপিসোড যোগ</b> করতে চান, নাকি <b>পরবর্তী</b> ধাপে যেতে চান?",
        reply_markup=builder.as_markup(), parse_mode="HTML")

@dp.message(AdminStates.waiting_for_quality)
async def fallback_quality(m: types.Message):
    await m.answer("⚠️ দয়া করে <b>কোয়ালিটি (টেক্সট)</b> লিখুন। অথবা /cancel লিখুন।", parse_mode="HTML")

# 🆕 মাল্টি-কোয়ালিটি লুপের বাটন — প্রথম কোয়ালিটির পরেও, নতুন কোয়ালিটির পরেও একই বাটন কাজ করে
async def safe_edit(c: types.CallbackQuery, text: str, reply_markup=None, alert: str = "✅ হয়ে গেছে!"):
    """🛡️ বুলেট-প্রুফ বাটন-এডিট: edit ব্যর্থ হলে (পুরনো মেসেজ/নেটওয়ার্ক-ঝামেলা) নতুন মেসেজ পাঠায় —
    বাটন কখনো সাইলেন্ট-ফেইল করে না, স্পিনারও আর আটকে থাকে না ("বাটন কাজ করছে না" ফিক্স)"""
    try:
        await c.message.edit_text(text, reply_markup=reply_markup, parse_mode="HTML")
    except Exception:
        try:
            await bot.send_message(c.from_user.id, text, reply_markup=reply_markup, parse_mode="HTML")
        except Exception: pass
    try: await c.answer(alert)
    except Exception: pass

@dp.callback_query(StateFilter(AdminStates.waiting_for_quality, AdminStates.waiting_for_more_quality), F.data == "more_quality")
async def add_more_quality_cb(c: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    files = data.get("files") or []
    # শেষ ফাইলের কোয়ালিটি এখনো না লিখলে আগে সেটা লিখতে বলা হয় — নাহলে কোয়ালিটি-ছাড়া ফাইল জমে যেত
    if files and not files[-1].get("quality"):
        return await c.answer("⚠️ আগে শেষ ফাইলটির কোয়ালিটি/এপিসোড লিখুন!", show_alert=True)
    await state.set_state(AdminStates.waiting_for_more_file)
    await safe_edit(c, "✅ ঠিক আছে! এবার <b>পরবর্তী ফাইলটা শেয়ার</b> করুন (ভিডিও/ডকুমেন্ট)।", alert="📥 নতুন ফাইল পাঠান")

@dp.callback_query(StateFilter(AdminStates.waiting_for_quality, AdminStates.waiting_for_more_quality), F.data == "quality_done")
async def quality_done_next_cb(c: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    files = data.get("files") or []
    if files and not files[-1].get("quality"):
        return await c.answer("⚠️ আগে শেষ ফাইলটির কোয়ালিটি/এপিসোড লিখুন!", show_alert=True)
    # 🆕 ছোট→বড় ক্রমে সাজিয়ে সামারি দেখানো (state-এও সাজানো লিস্ট জমা থাকবে)
    files = _sorted_upload_files(files)
    await state.update_data(files=files)
    # 🆕 পেন্ডিং ব্যাচ-টাইমার বাতিল (পুরনো মেসেজের বাটন চাপলেও পরে স্ট্রে সামারি না যায়)
    if c.message: _cancel_batch_timer((c.message.chat.id, c.from_user.id))
    quals = [f.get("quality") or "?" for f in files]
    summary = ", ".join(str(q) for q in quals)
    if data.get("ntype") == "series":
        # 🆕 সিরিজ-মোড: EP-নম্বরগুলো থেকে রেঞ্জ — "EP 1-10" (মালিকের রিকোয়েস্ট)
        rng = _ep_range_label(files)
        if rng:
            await state.update_data(ep_range=rng)
            summary = f"{rng} ({len([q for q in quals if str(q).upper().startswith('EP')])}টি এপিসোড)"
    # 🆕 ক্যাটাগরি আগেই বেছে নেওয়া থাকলে (নতুন ফ্লো: ntype → ক্যাটাগরি → থাম্বনেল → নাম → এই ধাপ)
    #    দ্বিতীয়বার জিজ্ঞেস করা হবে না — সরাসরি অ্যাকশন-মেনু (লগ/ব্রডকাস্ট/অ্যাড-অনলি)
    if data.get("categories"):
        return await _show_destination_menu(c, state)
    await state.set_state(AdminStates.waiting_for_cats)  # 🗑️ সাল-স্টেপ বাদ (টাইটেলেই লেখা থাকে) — সরাসরি ক্যাটাগরি
    await safe_edit(c, f"✅ মোট <b>{len(files)}টি</b> ফাইল যোগ হয়েছে: <b>{summary}</b>\n\nএবার <b>ক্যাটাগরি সিলেক্ট</b> করুন।", reply_markup=_cats_kb([]), alert="🎯 ক্যাটাগরি সিলেক্ট")

@dp.callback_query(AdminStates.waiting_for_cats, F.data.startswith("selcat_"))
async def process_category_selection(c: types.CallbackQuery, state: FSMContext):
    try:
        index = int(c.data.split("_")[1])
        cat = CATEGORIES[index]
    except Exception:
        return await c.answer("⚠️ বাটনটি আর কাজ করছে না, আবার চেষ্টা করুন।", show_alert=True)
    data = await state.get_data()
    selected_cats = data.get("categories", [])
    if cat in selected_cats: selected_cats.remove(cat)
    else: selected_cats.append(cat)
    await state.update_data(categories=selected_cats)
    
    builder = InlineKeyboardBuilder()
    for i, ct in enumerate(CATEGORIES):
        prefix = "✅ " if ct in selected_cats else ""
        builder.button(text=f"{prefix}{ct}", callback_data=f"selcat_{i}")
    builder.button(text="✅ Done", callback_data="cats_done")
    builder.adjust(3) # এখানে 2 থেকে 3 করা হয়েছে
    # 🛡️ এডিট ফেইল হলেও (পুরনো মেসেজ/নেটওয়ার্ক) বাটন সাইলেন্ট থাকবে না
    try:
        await c.message.edit_reply_markup(reply_markup=builder.as_markup())
    except Exception: pass
    await c.answer()

async def _show_destination_menu(c: types.CallbackQuery, state: FSMContext):
    """🎯 আপলোডের শেষ ধাপ — আমাদের নিজের সিস্টেম: লগ/ব্রডকাস্ট/অ্যাড-অনলি (অক্ষত)।
    মুভি-মোডে "পরবর্তীতে যান" আর সিরিজ-মোডে ক্যাটাগরি-Done — দুই পথ থেকেই এখানে আসে।
    🆕 মালিকের নতুন শিডিউল-সিস্টেম: ওদের বটের মতো "⏰ শিডিউল করুন" বাটনও এখানেই —
    চাপলে কাউন্টডাউন (১০/২০/৩০ মিনিট, ১ ঘণ্টা বা নিজের মতো) বেছে নিয়ে পরে অটো-পাবলিশ হবে।"""
    builder = InlineKeyboardBuilder()
    builder.button(text="📝 Log Only (No Broadcast)", callback_data="action_log_only")
    builder.button(text="🚀 New Movie (Broadcast & Log)", callback_data="action_new_bcast")
    builder.button(text="➕ Add File Only (No Broadcast)", callback_data="action_add_file")
    builder.button(text="⏰ শিডিউল করুন (পরে অটো-পাবলিশ)", callback_data="action_schedule")
    builder.adjust(1)
    await safe_edit(c,
        "✅ সব তথ্য নেওয়া হয়েছে!\n\n👇 এখন আপনি কি করতে চান তা নিচের যেকোনো একটি বাটনে ক্লিক করে নির্বাচন করুন:\n\n"
        "📝 <b>Log Only</b> → লগ চ্যানেলে পোস্ট হবে, ব্রডকাস্ট হবে না\n"
        "🚀 <b>Broadcast & Log</b> → লগ + সব ইউজারকে নোটিফিকেশন\n"
        "➕ <b>Add File Only</b> → শুধু ওয়েব অ্যাপে যুক্ত হবে, লগ/ব্রডকাস্ট কিছুই হবে না\n"
        "⏰ <b>শিডিউল করুন</b> → এখনই না দিয়ে পরে (১০/২০/৩০ মিনিট, ১ ঘণ্টা বা নিজের মতো সময়) অটোমেটিক পাবলিশ হবে",
        reply_markup=builder.as_markup(), alert="🎯 এবার অ্যাকশন বাটন")

@dp.callback_query(AdminStates.waiting_for_cats, F.data == "cats_done")
async def finish_category_selection(c: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    selected_cats = data.get("categories", [])
    if not selected_cats: return await c.answer("⚠️ অন্তত ১টি সিলেক্ট করুন!", show_alert=True)
    # 🆕 সিরিজ-মোড: ক্যাটাগরির পরেই মালিক বেছে নেবে — আলাদা এপিসোড নাকি কম্বাইন্ড (ফুল সিজন এক ভিডিওতে)?
    # (মালিকের নির্দেশ: "পরবর্তী ধাপের আগে আরেকটা বাটন থাকবে কম্বাইন্ড")
    if data.get("ntype") == "series":
        await state.set_state(AdminStates.waiting_for_combine_choice)
        await safe_edit(c,
            "✅ ক্যাটাগরি সেট!\n\n"
            "❓ এই সিরিজের এপিসোডগুলো <b>কীভাবে যোগ করবেন</b>?\n\n"
            "📺 <b>আলাদা এপিসোড</b> → EP 1, EP 2, EP 3… একটা একটা ভিডিও (সব একসাথে ছেড়ে দিলে বট নিজেই EP-নম্বর ধরে সাজাবে)\n"
            "🎞 <b>কম্বাইন্ড</b> → পুরো সিজন/পার্ট একটাই ভিডিওতে (যেমন: EP 1-10 এক ভিডিওতে, বা EP 01-05 + EP 06-10 দুই ভিডিওতে) — লেবেল আপনি নিজে লিখবেন",
            reply_markup=_combine_choice_kb(), alert="🎞 কম্বাইন্ড বাছাই")
        return
    kind = "মুভির"
    await state.set_state(AdminStates.waiting_for_photo)
    await safe_edit(c, f"✅ ক্যাটাগরি সেট!\n\n🖼️ এবার {kind} <b>পোস্টার/ছবি (Thumbnail)</b> পাঠান (পোস্টার ছাড়া আপলোড করতে চাইলে <b>/skip</b> লিখুন)।", alert="🖼️ থাম্বনেল ধাপ")
    return

# ==========================================
# 7.4c 🆕 কম্বাইন্ড মোড (ওয়েব সিরিজ) — মালিকের নির্দেশ:
#   কখনো পুরো সিজন একটাই ভিডিওতে থাকে (যেমন: EP 1-10 এক ভিডিও, বা EP 01-05 + EP 06-10 দুই
#   ভিডিও, বা 'EP 121-128 Combo' আলাদা এপিসোডের পাশাপাশি)। সেজন্য:
#   ১) ক্যাটাগরির পরে বাছাই: "📺 আলাদা এপিসোড" নাকি "🎞 কম্বাইন্ড (ফুল সিজন এক ভিডিওতে)"।
#   ২) কম্বাইন্ড বাছলে: ফাইল শেয়ার → লেবেল মালিক নিজের মতো লিখবে (EP 1-10 / Season 1
#      Combined / সিজন 1 কম্বাইন্ড — যা খুশি) → "আরো ফাইল শেয়ার করবা নাকি পরবর্তীতে যাবা"।
#   ৩) সেশন-মাঝেও (আলাদা-এপিসোড মোডে) '🎞 কম্বাইন্ড ফাইল যোগ করুন' বাটন থাকবে — এপিসোড
#      আর কম্বাইন্ড একই সেশনে মিশতে পারবে (ওয়েব অ্যাপে যেমন পাশাপাশি দেখায়)।
#   কম্বাইন্ড লেবেলে EP-নম্বর-ডুপ্লিকেট-চেক হয় না — 'EP 121-128 Combo' আর 'EP 121'
#   পাশাপাশি থাকতে পারে; শুধু হুবহু একই লেবেল দিলে ডুপ্লিকেট জানানো হয়।
# ==========================================
def _combine_choice_kb():
    builder = InlineKeyboardBuilder()
    builder.button(text="📺 আলাদা এপিসোড (EP 1, EP 2…)", callback_data="combine_eps")
    builder.button(text="🎞 কম্বাইন্ড (ফুল সিজন এক ভিডিওতে)", callback_data="combine_combined")
    builder.button(text="❌ বাতিল করুন", callback_data="ntype_cancel")
    builder.adjust(1)
    return builder.as_markup()

@dp.callback_query(AdminStates.waiting_for_combine_choice, F.data == "combine_eps")
async def combine_eps_cb(c: types.CallbackQuery, state: FSMContext):
    # 📺 আলাদা এপিসোড: আগের মতোই ফ্লো — প্রথম ফাইল (EP01) অক্ষত রেখে থাম্বনেল → নাম → EP-কালেক্ট
    await state.set_state(AdminStates.waiting_for_photo)
    await safe_edit(c, "✅ ঠিক আছে!\n\n🖼️ এবার সিরিজের <b>পোস্টার/ছবি (Thumbnail)</b> পাঠান (পোস্টার ছাড়া আপলোড করতে চাইলে <b>/skip</b> লিখুন)।", alert="🖼️ থাম্বনেল ধাপ")

@dp.callback_query(AdminStates.waiting_for_combine_choice, F.data == "combine_combined")
async def combine_combined_cb(c: types.CallbackQuery, state: FSMContext):
    # 🎞 কম্বাইন্ড মোড: প্রথম অটো-ডিটেক্ট হওয়া ফাইল বাদ — কম্বাইন্ড ভিডিওগুলোই আসল ফাইল,
    # প্রতিটার লেবেল মালিক নিজে লিখবে (ফাইল → লেবেল → আরো ফাইল? → পরবর্তী)
    await state.update_data(files=[], pending_combined=[], combined_from="branch")
    await state.set_state(AdminStates.waiting_for_combined_file)
    await safe_edit(c,
        "🎞 <b>কম্বাইন্ড মোড চালু!</b>\n\n"
        "📤 এবার <b>ফুল-সিজন / কম্বাইন্ড ভিডিওটা শেয়ার করুন</b> — একটা হলে (EP 1-10 এক ভিডিও) বা একাধিক পার্ট হলে (EP 01-05, EP 06-10) একসাথে বা একটা একটা করে দিতে পারেন।\n"
        "✍️ প্রতিটা ফাইলের পরে আমি <b>লেবেল লিখতে</b> বলব — আপনি নিজের মতো লিখবেন (যেমন: EP 1-10, Season 1 Combined, সিজন 1 কম্বাইন্ড)।",
        alert="🎞 কম্বাইন্ড মোড")

@dp.message(AdminStates.waiting_for_combined_file, F.content_type.in_({'video', 'document'}))
async def receive_combined_file(m: types.Message, state: FSMContext):
    fid = m.video.file_id if m.video else m.document.file_id
    ftype = "video" if m.video else "document"
    await state.update_data(file_id=fid, file_type=ftype)
    await state.set_state(AdminStates.waiting_for_combined_label)
    await m.answer(
        "✅ ফাইল পেয়েছি!\n\n"
        "✍️ এবার এই ফাইলের <b>লেবেল নিজের মতো লিখুন</b> — যেমন: <b>EP 1-10</b>, <b>EP 01-05</b>, <b>EP 121-128 Combo</b>, <b>Season 1 Combined</b>, <b>সিজন 1 কম্বাইন্ড</b>…\n"
        "🏷️ এই লেখাটাই ওয়েব অ্যাপে ডাউনলোড-বাটনের নাম হিসেবে দেখাবে।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_combined_file)
async def fallback_combined_file(m: types.Message):
    await m.answer("⚠️ শুধুমাত্র <b>ভিডিও/ডকুমেন্ট ফাইল</b> পাঠান। বাতিল করতে /cancel লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_combined_label, F.content_type.in_({'video', 'document'}))
async def buffer_combined_file(m: types.Message, state: FSMContext):
    # একসাথে একাধিক পার্ট ছেড়ে দিলে বাকিগুলো বাফার — লেবেল একটা একটা করে চাওয়া হবে
    data = await state.get_data()
    pend = data.get("pending_combined") or []
    fid = m.video.file_id if m.video else m.document.file_id
    pend.append({"file_id": fid, "file_type": "video" if m.video else "document"})
    await state.update_data(pending_combined=pend)
    await m.answer(
        f"📄 আরেকটা ফাইল বাফার হয়েছে (মোট {len(pend)}টা অপেক্ষমাণ)। আগে বর্তমান ফাইলের <b>লেবেল</b> লিখুন — তারপর এগুলোরও একটা একটা করে লেবেল চাওয়া হবে।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_combined_label, F.text)
async def receive_combined_label(m: types.Message, state: FSMContext):
    label = (m.text or "").strip()[:60]
    data = await state.get_data()
    files = data.get("files") or []
    # কম্বাইন্ড লেবেলে হুবহু-মিল হলেই ডুপ্লিকেট ('EP 121-128 Combo' আর 'EP 121' পাশাপাশি থাকতে পারে)
    if any(str(f.get("quality") or "").strip().lower() == label.lower() for f in files):
        await m.answer(f"⚠️ <b>ডুপ্লিকেট!</b> \"{label}\" লেবেলটা অলরেডি আছে ✅ — অন্য কিছু লিখুন।", parse_mode="HTML")
        return
    files.append({"file_id": data.get("file_id"), "file_type": data.get("file_type"), "quality": label})
    files = _sorted_upload_files(files)
    pend = data.get("pending_combined") or []
    if pend:
        nxt = pend.pop(0)
        await state.update_data(files=files, pending_combined=pend, file_id=nxt["file_id"], file_type=nxt["file_type"])
        await m.answer(
            f"✅ \"{label}\" জমা হয়েছে — এখন মোট <b>{len(files)}টি</b> ফাইল।\n\n"
            f"✍️ এবার <b>পরের ফাইলটার লেবেল</b> লিখুন (বাফারে আরও {len(pend)}টা অপেক্ষমাণ)।", parse_mode="HTML")
        return
    await state.update_data(files=files)
    if data.get("combined_from") == "collect":
        # 🆕 সেশন-মাঝে কম্বাইন্ড যোগ শেষ → আবার আলাদা-এপিসোড কালেক্টে ফেরা —
        # আপডেটেড লিস্টসহ সামারি নতুন মেসেজে (ফাইলের নিচে) যায়
        await state.set_state(AdminStates.waiting_for_more_files_auto)
        await bot.send_message(m.chat.id, _collect_text(files, "series"), reply_markup=_collect_kb("series"), parse_mode="HTML")
        return
    rng = _ep_range_label(files)
    rng_line = f"\n📈 এপিসোড-রেঞ্জ: <b>{rng}</b>" if rng else ""
    await state.set_state(AdminStates.waiting_for_combined_file)
    await m.answer(
        f"✅ ঠিক আছে! \"{label}\" জমা হয়েছে — এখন মোট <b>{len(files)}টি</b> ফাইল।{rng_line}\n\n"
        "📤 <b>আরো ফাইল শেয়ার করতে চাইলে শেয়ার করুন</b> (যেমন: পরের পার্ট / সিজন 2) —\n"
        "আর সব ফাইল শেষ হলে নিচের <b>পরবর্তীতে যান</b> বাটনে ক্লিক করুন 👇",
        reply_markup=_combined_kb(), parse_mode="HTML")

@dp.callback_query(AdminStates.waiting_for_combined_file, F.data == "combined_done")
async def combined_more_done_cb(c: types.CallbackQuery, state: FSMContext):
    # ➡️ কম্বাইন্ড মোডের 'পরবর্তীতে যান' — আগের ধাপগুলোই (লগ/ব্রডকাস্ট/অ্যাড-অনলি মেনু)
    data = await state.get_data()
    if not (data.get("files") or []):
        return await c.answer("⚠️ অন্তত ১টা কম্বাইন্ড ফাইল শেয়ার করুন!", show_alert=True)
    await _show_destination_menu(c, state)

@dp.callback_query(StateFilter(AdminStates.waiting_for_more_files_auto, AdminStates.waiting_for_more_file), F.data == "add_combined")
async def add_combined_cb(c: types.CallbackQuery, state: FSMContext):
    # 🆕 সেশন-মাঝে কম্বাইন্ড: আলাদা এপিসোডের সেশনেই 'EP 121-128 Combo'-জাতীয় ফাইল যোগ করা যায়;
    #    লেবেল লেখা হলে আবার আলাদা-এপিসোড কালেক্টে ফিরে যাওয়া হয়
    if c.message: _cancel_batch_timer((c.message.chat.id, c.from_user.id))
    await state.update_data(combined_from="collect", pending_combined=[])
    await state.set_state(AdminStates.waiting_for_combined_file)
    await safe_edit(c,
        "🎞 <b>কম্বাইন্ড ফাইল যোগ করুন!</b>\n\n"
        "📤 কম্বাইন্ড ভিডিওটা শেয়ার করুন (যেমন: EP 121-128 একটাই ভিডিও) — শেয়ার করার পর আমি <b>লেবেল লিখতে</b> বলব, আপনি নিজের মতো লিখবেন (যেমন: <b>EP 121-128 Combo</b>)।\n"
        "✅ লেবেল লেখা হলে আবার আলাদা এপিসোড শেয়ার করতে ফিরে আসবেন।",
        alert="🎞 কম্বাইন্ড ফাইল")

# 🆕 মুভি-মোডের অটো-ফাইল-লুপ: টাইটেল দেওয়ার পর আরও কোয়ালিটি-ফাইল শেয়ার করলে
# কোয়ালিটি অটো-ডিটেক্ট হয়ে লিঙ্ক জমা হয় — আর ম্যানুয়ালে কিছু লিখতে হয় না।
@dp.message(AdminStates.waiting_for_more_files_auto, F.content_type.in_({'video', 'document'}))
async def receive_more_file_auto(m: types.Message, state: FSMContext):
    # 🆕 শেয়ার্ড কালেক্টর: একটাই স্ট্যাটাস-মেসেজ (এডিট হতে থাকে), ডুপ্লিকেট-ডিটেক্ট,
    #    ছোট→বড় অটো-সর্ট আর সিরিজ-মোডে EP-নম্বর ডিটেক্ট — সব এক জায়গায়।
    await _collect_more_file(m, state)

@dp.callback_query(StateFilter(AdminStates.waiting_for_more_files_auto, AdminStates.waiting_for_more_file, AdminStates.waiting_for_more_quality), F.data == "more_files_done")
async def more_files_done_cb(c: types.CallbackQuery, state: FSMContext):
    # ➡️ "পরবর্তীতে যান" — ওদের বটের "এখনই পাবলিশ"-এর বদলে আমাদের নিজের সিস্টেম (লগ/ব্রডকাস্ট/অ্যাড-অনলি)
    data = await state.get_data()
    files = data.get("files") or []
    if files and not files[-1].get("quality"):
        return await c.answer("⚠️ আগে শেষ ফাইলটির কোয়ালিটি সেট করুন!", show_alert=True)
    # 🆕 পেন্ডিং ব্যাচ-টাইমার বাতিল — পরে আর কোনো অপ্রয়োজনীয় সামারি-মেসেজ যাবে না
    if c.message: _cancel_batch_timer((c.message.chat.id, c.from_user.id))
    await _show_destination_menu(c, state)

# (পুরনো এক-ফাইল ডেটার সাথেও সামঞ্জস্য — files না থাকলে আগের quality ফিল্ডই দেখায়)
def _post_quals(data):
    files = data.get("files") or []
    quals = [f.get("quality") for f in files if f.get("quality")]
    if not quals and data.get("quality"): quals = [data["quality"]]
    # 🆕 ছোট→বড় ক্রমে দেখানো (480p → 720p → 1080p, EP 1 → EP 10) — লগ/ব্রডকাস্ট/কনফার্মেশন সব জায়গায়
    quals = [str(d.get("quality")) for d in _sorted_upload_files([{"quality": q} for q in quals])]
    return quals or ["HD"]

async def send_log_post(data, selected_cats, movie_id):
    if not LOG_CHANNEL_ID:
        return False, "লগ চ্যানেল সেট নেই — লগ চ্যানেল থেকে একটা টেক্সট মেসেজ ফরোয়ার্ড করে /setlogchannel দিন"
    try:
        if movie_id:
            # 🎬 লগ-চ্যানেলের Watch Now (মালিকের ৫ম রাউন্ড — রেফারেন্স বটের ফ্লো): চাপলে ইউজার বটে স্টার্ট হয়ে
            # মুভির সব ফাইল সরাসরি পাবে (?start=m_<movie_id> → _start_flow-এর m_ ব্লক), ফাইলের Watch Now বাটনে
            # আবার মুভির পোস্টার/ডাউনলোড পেজ খুলবে। ব্রডকাস্ট-পোস্ট আগের মতোই startapp (সরাসরি মিনি-অ্যাপ)।
            watch_btn = [types.InlineKeyboardButton(text="🎬 Watch Now", url=f"https://t.me/{BOT_USERNAME}?start=m_{movie_id}")]
        elif APP_URL:
            watch_btn = [types.InlineKeyboardButton(text="🎬 Watch Now", url=APP_URL)]
        else:
            watch_btn = [types.InlineKeyboardButton(text="🎬 Watch Now", url=f"https://t.me/{BOT_USERNAME}")]
        log_kb = [
            watch_btn,
            [types.InlineKeyboardButton(text="📥 ডাউনলোড কিভাবে করবেন", url="https://t.me/SakibMovieBox/62")],
            [types.InlineKeyboardButton(text="📝 Request Movie", url="https://t.me/requestmoviebox")]
        ]
        log_markup = types.InlineKeyboardMarkup(inline_keyboard=log_kb)
        quals = _post_quals(data)
        q_label = "Episodes" if _is_series_quals(quals) else "Quality"
        q_text = (str(data.get("ep_range")) + " (সম্পূর্ণ)") if data.get("ep_range") else ", ".join(str(q) for q in quals)  # 🆕 সিরিজ-মোডে "EP 1-10" রেঞ্জ
        log_text = f"🎬 <b>New Movie Uploaded</b>\n\n🏷 Title: <b>{data['title']}</b>\n📺 {q_label}: <b>{q_text}</b>\n📂 Categories: {', '.join(selected_cats)}\n\n👤 Uploaded by Admin"
        # 🆗 পোস্টার ছাড়া আপলোড হলে ছবির বদলে টেক্সট পোস্ট যাবে —
        # (আগে পোস্টার না থাকলে send_photo ফেল করত আর চুপচাপ পোস্ট যেত না, অথচ বট "পোস্ট হয়েছে" বলত)
        if data.get("photo_id"):
            await bot.send_photo(LOG_CHANNEL_ID, photo=data["photo_id"], caption=log_text, parse_mode="HTML", reply_markup=log_markup)
        else:
            await bot.send_message(LOG_CHANNEL_ID, log_text, parse_mode="HTML", reply_markup=log_markup)
        return True, None
    except Exception as e:
        # 🛟 প্রাইমারি পোস্ট কোনো কারণে ব্যর্থ হলে বাটন ছাড়া প্লেইন টেক্সট পোস্ট অন্তত যেন যায়
        try:
            link_line = f"\n🔗 দেখুন: https://t.me/{BOT_USERNAME}?start=m_{movie_id}\n" if movie_id else ""
            plain = f"🎬 <b>New Movie Uploaded</b>\n\n🏷 Title: <b>{data['title']}</b>\n📺 {q_label}: <b>{q_text}</b>\n📂 Categories: {', '.join(selected_cats)}\n{link_line}\n👤 Uploaded by Admin"
            await bot.send_message(LOG_CHANNEL_ID, plain, parse_mode="HTML")
            return True, f"পোস্ট বাটন ছাড়া গেছে (কারণ: {e})"
        except Exception as e2:
            return False, str(e2)


# নতুন মুভি হিসেবে ব্রডকাস্ট করার ফাংশন (DB + লগ পোস্ট + সব ইউজারকে নোটিফিকেশন)
@dp.callback_query(F.data == "action_new_bcast")
async def action_new_broadcast(c: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    # 🛡️ সেশন-গার্ড: বট-রিস্টার্ট/ক্যান্সেলের পর পুরনো অ্যাকশন-বাটনে চাপলে ডেটা খালি থাকে —
    # আগে এখানে KeyError হয়ে বাটন চুপচাপ মরে যেত (স্পিনার ঘুরতেই থাকত)। এখন সুন্দর বার্তা যাবে।
    if not data.get("title"):
        await state.clear()
        return await safe_edit(c, "⚠️ <b>এই আপলোড-সেশনটি আর নেই!</b> (বট রিস্টার্ট হয়েছে বা প্রসেস বাতিল হয়েছে)\n\n📥 নতুন করে আপলোড শুরু করতে শুধু ফাইলটা আবার পাঠান।", alert="⚠️ সেশন মেয়াদ শেষ")
    selected_cats = data.get("categories", [])
    await state.clear()
    
    # 🆕 মাল্টি-কোয়ালিটি: যতগুলো ফাইল যোগ করা হয়েছে সব একই টাইটেলে আলাদা ডক হিসেবে জমে —
    # ওয়েব অ্যাপ টাইটেল-গ্রুপ করে ডাউনলোড পপ-আপে সব কোয়ালিটির বাটন একসাথে দেখায়
    # 🆕 ছোট→বড় ক্রমেই DB-তে জমবে (480p → 720p → 1080p / EP 1 → EP 10)
    files = _sorted_upload_files(data.get("files") or [{"file_id": data.get("file_id"), "file_type": data.get("file_type"), "quality": data.get("quality") or "HD"}])
    await _mark_new_ep_if_existing(data["title"])  # 🎞 আগের সিরিজে নতুন EP এলে ২৪ ঘণ্টার অটো-উল্টানো চালু
    movie_id = None
    for f in files:
        doc = {"title": data["title"], "quality": f.get("quality") or "HD", "photo_id": data["photo_id"], "file_id": f["file_id"], "file_type": f["file_type"], "year": data.get("year", "N/A"), "categories": selected_cats, "clicks": 0, "views": 0, "created_at": datetime.datetime.utcnow()}
        mid = (await db.movies.insert_one(doc)).inserted_id
        if movie_id is None: movie_id = mid

    # 🔔 মুভি অ্যালার্ট (নতুন): আপলোড শেষ হতেই যাদের "Alert" অন ছিল তাদের বটে অটো-নোটিফিকেশন চলে যায় (একবারই)
    try: await notify_alert_users(data["title"], str(movie_id) if movie_id else None)
    except Exception as _ae: print(f"alert hook error: {_ae}")
    # 📩 রিকোয়েস্ট-অ্যালার্ট (মালিকের নতুন নির্দেশ): আপলোড হতেই **সাথে সাথে** মেনশন+পোস্টারসহ খবর যাবে —
    # (আগে ব্রডকাস্ট-কিউ শেষ হওয়ার পরে যেত, বড় ব্রডকাস্টে ঘণ্টা-পরিমাণ দেরি হত; এখন তাৎক্ষণিক।
    # রিকোয়েস্ট 'done' মার্ক হয়ে যায়, তাই run_movie_broadcast-এর পরের ডাকে ডুপ্লিকেট হবে না)
    try: await notify_requesters_on_upload(data, str(movie_id) if movie_id else None)
    except Exception as _re: print(f"requester hook error: {_re}")

    # 🎯 এখন লগ পোস্টের আসল ফলাফল দেখানো হয় — ব্যর্থ হলে আর ভুয়া "পোস্ট হয়েছে" বলা হবে না
    ok, err = await send_log_post(data, selected_cats, str(movie_id))
    if ok:
        log_line = "📝 লগ চ্যানেলে পোস্ট হয়েছে।" + (f"\n⚠️ ছোট সমস্যা: {err}" if err else "")
    else:
        log_line = f"⚠️ <b>লগ পোস্ট ব্যর্থ হয়েছে!</b>\nকারণ: <code>{err}</code>\n🔧 চেক করুন: বট কি লগ চ্যানেলে অ্যাডমিন আছে? /testlog দিয়ে টেস্ট করুন।"
    # 🛡️ safe_edit: পুরনো/ইন-অ্যাক্সেসিবল মেসেজেও ক্র্যাশ হয় না — নতুন মেসেজে কনফার্মেশন যায়
    await safe_edit(c, f"🎉 <b>{data['title']} [{', '.join(_post_quals(data))}]</b> সফলভাবে যুক্ত হয়েছে!\n\n{log_line}\n⏳ <b>ব্রডকাস্ট কিউতে যোগ করা হয়েছে...</b>\nআপনি চাইলে আরও মুভি আপলোড করতে পারেন, বট একটি একটি করে ইউজারদের কাছে মেসেজ পাঠাবে।", alert="🚀 ব্রডকাস্ট শুরু হচ্ছে...")

    await broadcast_queue.put({"data": data, "selected_cats": selected_cats, "admin_id": c.from_user.id, "movie_id": str(movie_id)})



# 📝 শুধু লগ চ্যানেলে পোস্ট হবে (DB-তে মুভি যুক্ত হবে, কিন্তু কোনো ব্রডকাস্ট হবে না)
@dp.callback_query(F.data == "action_log_only")
async def action_log_only(c: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    # 🛡️ সেশন-গার্ড (উপরের action_new_broadcast-এর মতোই — পুরনো বাটনে KeyError/স্পিনার আর হবে না)
    if not data.get("title"):
        await state.clear()
        return await safe_edit(c, "⚠️ <b>এই আপলোড-সেশনটি আর নেই!</b> (বট রিস্টার্ট হয়েছে বা প্রসেস বাতিল হয়েছে)\n\n📥 নতুন করে আপলোড শুরু করতে শুধু ফাইলটা আবার পাঠান।", alert="⚠️ সেশন মেয়াদ শেষ")
    selected_cats = data.get("categories", [])
    await state.clear()
    
    # 🆕 মাল্টি-কোয়ালিটি: যতগুলো ফাইল যোগ করা হয়েছে সব একই টাইটেলে আলাদা ডক হিসেবে জমে —
    # ওয়েব অ্যাপ টাইটেল-গ্রুপ করে ডাউনলোড পপ-আপে সব কোয়ালিটির বাটন একসাথে দেখায়
    # 🆕 ছোট→বড় ক্রমেই DB-তে জমবে (480p → 720p → 1080p / EP 1 → EP 10)
    files = _sorted_upload_files(data.get("files") or [{"file_id": data.get("file_id"), "file_type": data.get("file_type"), "quality": data.get("quality") or "HD"}])
    await _mark_new_ep_if_existing(data["title"])  # 🎞 আগের সিরিজে নতুন EP এলে ২৪ ঘণ্টার অটো-উল্টানো চালু
    movie_id = None
    for f in files:
        doc = {"title": data["title"], "quality": f.get("quality") or "HD", "photo_id": data["photo_id"], "file_id": f["file_id"], "file_type": f["file_type"], "year": data.get("year", "N/A"), "categories": selected_cats, "clicks": 0, "views": 0, "created_at": datetime.datetime.utcnow()}
        mid = (await db.movies.insert_one(doc)).inserted_id
        if movie_id is None: movie_id = mid

    # 🔔 মুভি অ্যালার্ট (নতুন): আপলোড শেষ হতেই যাদের "Alert" অন ছিল তাদের বটে অটো-নোটিফিকেশন চলে যায় (একবারই)
    try: await notify_alert_users(data["title"], str(movie_id) if movie_id else None)
    except Exception as _ae: print(f"alert hook error: {_ae}")
    # 📩 রিকোয়েস্ট-অ্যালার্ট (মালিকের নতুন নির্দেশ): মুভি আপলোড হলেই রিকোয়েস্টকারীরা মেনশন+পোস্টারসহ খবর পাবে —
    # লগ-অনলি আপলোডেও এই অ্যালার্ট যাবে (আগে শুধু ব্রডকাস্ট-পথে যেত)
    try: await notify_requesters_on_upload(data, str(movie_id) if movie_id else None)
    except Exception as _re: print(f"requester hook error: {_re}")

    # 🎯 এখন লগ পোস্টের আসল ফলাফল দেখানো হয় — ব্যর্থ হলে আর ভুয়া "পোস্ট হয়েছে" বলা হবে না
    ok, err = await send_log_post(data, selected_cats, str(movie_id))
    if ok:
        log_line = "📝 লগ চ্যানেলে পোস্ট হয়েছে।" + (f"\n⚠️ ছোট সমস্যা: {err}" if err else "")
    else:
        log_line = f"⚠️ <b>লগ পোস্ট ব্যর্থ হয়েছে!</b>\nকারণ: <code>{err}</code>\n🔧 চেক করুন: বট কি লগ চ্যানেলে অ্যাডমিন আছে? /testlog দিয়ে টেস্ট করুন।"
    await safe_edit(c, f"✅ <b>{data['title']} [{', '.join(_post_quals(data))}]</b> সফলভাবে যুক্ত হয়েছে!\n\n{log_line}\n❌ কোনো ব্রডকাস্ট পাঠানো হয়নি।", alert="📝 লগ পোস্ট হয়েছে!" if ok else "⚠️ লগ পোস্ট ব্যর্থ!")


# শুধু ফাইল অ্যাড করার ফাংশন (কোনো ব্রডকাস্ট বা লগ হবে না)
@dp.callback_query(F.data == "action_add_file")
async def action_add_file_only(c: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    # 🛡️ সেশন-গার্ড (পুরনো অ্যাকশন-বাটনে KeyError/স্পিনার আর হবে না)
    if not data.get("title"):
        await state.clear()
        return await safe_edit(c, "⚠️ <b>এই আপলোড-সেশনটি আর নেই!</b> (বট রিস্টার্ট হয়েছে বা প্রসেস বাতিল হয়েছে)\n\n📥 নতুন করে আপলোড শুরু করতে শুধু ফাইলটা আবার পাঠান।", alert="⚠️ সেশন মেয়াদ শেষ")
    selected_cats = data.get("categories", [])
    await state.clear()
    
    # 🆕 মাল্টি-কোয়ালিটি: সব ফাইল একই টাইটেলে আলাদা ডক হিসেবে জমে (দেখুন action_new_broadcast)
    # 🆕 ছোট→বড় ক্রমেই DB-তে জমবে (480p → 720p → 1080p / EP 1 → EP 10)
    files = _sorted_upload_files(data.get("files") or [{"file_id": data.get("file_id"), "file_type": data.get("file_type"), "quality": data.get("quality") or "HD"}])
    await _mark_new_ep_if_existing(data["title"])  # 🎞 আগের সিরিজে নতুন EP এলে ২৪ ঘণ্টার অটো-উল্টানো চালু
    for f in files:
        await db.movies.insert_one({"title": data["title"], "quality": f.get("quality") or "HD", "photo_id": data["photo_id"], "file_id": f["file_id"], "file_type": f["file_type"], "year": data.get("year", "N/A"), "categories": selected_cats, "clicks": 0, "views": 0, "created_at": datetime.datetime.utcnow()})

    # 🔔 মুভি অ্যালার্ট (নতুন): শুধু ফাইল-অ্যাডেও মুভি অ্যাপে চলে আসে — তাই অ্যালার্ট ম্যাচ হলে নোটিফিকেশন যাবে
    try: await notify_alert_users(data["title"], None)
    except Exception as _ae: print(f"alert hook error: {_ae}")
    # 📩 রিকোয়েস্ট-অ্যালার্ট: ফাইল-অ্যাড-অনলি পথেও মুভি আপলোড হলো — রিকোয়েস্টকারীরা খবর পাবে
    try: await notify_requesters_on_upload(data, None)
    except Exception as _re: print(f"requester hook error: {_re}")
    
    await safe_edit(c, f"✅ <b>{data['title']} [{', '.join(_post_quals(data))}]</b> সফলভাবে যুক্ত হয়েছে!\n\n❌ কোনো ব্রডকাস্ট বা লগ পোস্ট করা হয়নি। ফাইলটি শুধুমাত্র ওয়েব অ্যাপে যুক্ত হয়েছে।", alert="✅ ফাইল অ্যাড হয়েছে!")

# ==========================================
# ⏰ শিডিউল-সিস্টেম (মালিকের নতুন নির্দেশ — ওদের বটের "⏰ শিডিউল করুন" এর আমাদের ভার্সন):
#   • আপলোডের শেষ ধাপে "⏰ শিডিউল করুন" বাটন → কাউন্টডাউন (১০/২০/৩০ মিনিট, ১ ঘণ্টা বা ✍️ নিজের মতো)
#   • তারপর "কিভাবে দিতে চান?" → 🚀 ব্রডকাস্ট + লগ / 📝 শুধু লগ
#   • সময় হলে বট নিজে থেকেই পাবলিশ করে (schedule_worker ব্যাকগ্রাউন্ডে চলে)
#   • সিরিয়াল কিউ: মুভি ১ পাবলিশ হওয়ার পরেই মুভি ২-এর কাউন্টডাউন নতুন করে গোনা হয় (মালিকের নির্দেশ)
#   • অ্যাডমিন প্যানেলের "শিডিউল" ট্যাব থেকে টাইম বদলানো / এখনই পাবলিশ / বাতিল — সব মালিকের হাতে
#   • শিডিউল DB-তে থাকে — বট রিস্টার্ট হলেও চালু হয়ে যায় (FSM-মেমরি নয়)
# ==========================================
def _sched_minutes_kb():
    builder = InlineKeyboardBuilder()
    builder.button(text="⏱️ ১০ মিনিট পরে", callback_data="sched_min:10")
    builder.button(text="⏱️ ২০ মিনিট পরে", callback_data="sched_min:20")
    builder.button(text="⏱️ ৩০ মিনিট পরে", callback_data="sched_min:30")
    builder.button(text="🕐 ১ ঘণ্টা পরে", callback_data="sched_min:60")
    builder.button(text="✍️ নিজের মতো বসান (মিনিট)", callback_data="sched_min:custom")
    builder.button(text="❌ বাতিল করুন", callback_data="sched_cancel")
    builder.adjust(1)
    return builder.as_markup()

def _sched_dest_kb():
    builder = InlineKeyboardBuilder()
    builder.button(text="🚀 ব্রডকাস্ট + লগ (সব ইউজারকে)", callback_data="sched_dest:bcast")
    builder.button(text="📝 শুধু লগ চ্যানেলে", callback_data="sched_dest:log")
    builder.button(text="❌ বাতিল করুন", callback_data="sched_cancel")
    builder.adjust(1)
    return builder.as_markup()

@dp.callback_query(F.data == "action_schedule")
async def action_schedule_cb(c: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    if not data.get("title"):
        await state.clear()
        return await safe_edit(c, "⚠️ <b>এই আপলোড-সেশনটি আর নেই!</b> (বট রিস্টার্ট হয়েছে বা প্রসেস বাতিল হয়েছে)\n\n📥 নতুন করে আপলোড শুরু করতে শুধু ফাইলটা আবার পাঠান।", alert="⚠️ সেশন মেয়াদ শেষ")
    await state.set_state(AdminStates.waiting_for_sched_dest)
    await safe_edit(c,
        "⏰ <b>শিডিউল করুন!</b>\n\n"
        f"🎬 <b>{data['title']} [{', '.join(_post_quals(data))}]</b>\n\n"
        "❓ কত সময় পরে পাবলিশ হবে? নিচ থেকে বেছে নিন (বা নিজের মতো মিনিট লিখুন):",
        reply_markup=_sched_minutes_kb(), alert="⏰ শিডিউল-কাউন্টডাউন")

@dp.callback_query(AdminStates.waiting_for_sched_dest, F.data.startswith("sched_min:"))
async def sched_minutes_cb(c: types.CallbackQuery, state: FSMContext):
    val = (c.data or "").split(":", 1)[1]
    if val == "custom":
        await state.set_state(AdminStates.waiting_for_sched_custom)
        await safe_edit(c,
            "✍️ <b>নিজের মতো সময় বসান</b>\n\n"
            "🔢 কত <b>মিনিট</b> পরে পাবলিশ হবে — শুধু নম্বরটা লিখে পাঠান (যেমন: <code>15</code> বা <code>45</code>)।\n"
            "⚠️ ১ থেকে ১৪৪০ মিনিটের (২৪ ঘণ্টা) মধ্যে দিতে পারবেন।",
            alert="✍️ নিজের মতো মিনিট")
        return
    try: minutes = max(1, min(1440, int(val)))
    except Exception: return await c.answer("⚠️ সময়টা বোঝা যায়নি।", show_alert=True)
    await state.update_data(sched_minutes=minutes)
    await safe_edit(c,
        f"✅ ঠিক আছে — <b>{minutes} মিনিট</b> পরে পাবলিশ হবে!\n\n"
        "❓ এখন বলুন, শিডিউলটা <b>কিভাবে</b> দিতে চান?\n\n"
        "🚀 <b>ব্রডকাস্ট + লগ</b> → লগ-চ্যানেলে পোস্ট + সব ইউজারকে নোটিফিকেশন\n"
        "📝 <b>শুধু লগ</b> → শুধু লগ-চ্যানেলে পোস্ট হবে, ব্রডকাস্ট হবে না",
        reply_markup=_sched_dest_kb(), alert="🚀 ব্রডকাস্ট নাকি লগ?")

@dp.message(AdminStates.waiting_for_sched_custom, F.text)
async def sched_custom_minutes(m: types.Message, state: FSMContext):
    try:
        minutes = int((m.text or "").strip())
    except Exception:
        return await m.answer("⚠️ শুধু <b>নম্বর</b> লিখুন (যেমন: <code>15</code>) — কত মিনিট পরে পাবলিশ হবে।", parse_mode="HTML")
    if not (1 <= minutes <= 1440):
        return await m.answer("⚠️ ১ থেকে ১৪৪০ মিনিটের মধ্যে দিন (২৪ ঘণ্টার মধ্যে)।", parse_mode="HTML")
    await state.update_data(sched_minutes=minutes)
    await state.set_state(AdminStates.waiting_for_sched_dest)
    await m.answer(
        f"✅ ঠিক আছে — <b>{minutes} মিনিট</b> পরে পাবলিশ হবে!\n\n"
        "❓ এখন বলুন, শিডিউলটা <b>কিভাবে</b> দিতে চান?\n\n"
        "🚀 <b>ব্রডকাস্ট + লগ</b> → লগ-চ্যানেলে পোস্ট + সব ইউজারকে নোটিফিকেশন\n"
        "📝 <b>শুধু লগ</b> → শুধু লগ-চ্যানেলে পোস্ট হবে, ব্রডকাস্ট হবে না",
        reply_markup=_sched_dest_kb(), parse_mode="HTML")

@dp.message(AdminStates.waiting_for_sched_custom)
async def sched_custom_fallback(m: types.Message):
    await m.answer("⚠️ শুধু <b>নম্বর</b> লিখুন (যেমন: <code>15</code>)। বাতিল করতে নিচের বাতিল-বাটন বা /cancel দিন।", parse_mode="HTML")

@dp.callback_query(F.data == "sched_cancel")
async def sched_cancel_cb(c: types.CallbackQuery, state: FSMContext):
    await state.set_state(AdminStates.waiting_for_sched_dest)
    await _show_destination_menu(c, state)

@dp.callback_query(AdminStates.waiting_for_sched_dest, F.data.startswith("sched_dest:"))
async def sched_dest_cb(c: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    # 🛡️ সেশন-গার্ড (উপরের action_new_broadcast-এর মতোই)
    if not data.get("title"):
        await state.clear()
        return await safe_edit(c, "⚠️ <b>এই আপলোড-সেশনটি আর নেই!</b>\n\n📥 নতুন করে আপলোড শুরু করতে শুধু ফাইলটা আবার পাঠান।", alert="⚠️ সেশন মেয়াদ শেষ")
    action = "bcast" if (c.data or "").endswith("bcast") else "log"
    minutes = int(data.get("sched_minutes") or 30)
    selected_cats = data.get("categories", [])
    # 🎯 সিরিয়াল কিউ (মালিকের নির্দেশ): আগে থেকে কোনো শিডিউল অপেক্ষমাণ থাকলে নতুনটার কাউন্টডাউন
    # আগেরটা পাবলিশ হওয়ার পরেই নতুন করে গোনা হবে; না হলে এখন থেকে minutes পরে পাবলিশ।
    waiting_count = await db.scheduled_posts.count_documents({"status": "waiting"})
    now = datetime.datetime.utcnow()
    publish_at = (now + datetime.timedelta(minutes=minutes)) if waiting_count == 0 else None
    doc = {
        "data": dict(data), "selected_cats": selected_cats, "action": action,
        "minutes": minutes, "admin_id": c.from_user.id,
        "admin_name": (c.from_user.first_name or "Admin"),
        "title": data["title"], "quals": _post_quals(data),
        "status": "waiting", "created_at": now,
        "publish_at": publish_at, "published_at": None,
    }
    res = await db.scheduled_posts.insert_one(doc)
    await state.clear()
    pos = waiting_count + 1
    act_txt = "🚀 ব্রডকাস্ট + লগ" if action == "bcast" else "📝 শুধু লগ চ্যানেল"
    if publish_at:
        pub_txt = publish_at.strftime("%H:%M")
        body = (f"⏰ <b>শিডিউল কনফার্মড!</b>\n\n🎬 <b>{data['title']} [{', '.join(_post_quals(data))}]</b>\n"
                f"⚙️ {act_txt} • ⏱️ {minutes} মিনিট পরে (আনুমানিক <b>{pub_txt}</b>-এ অটো-পাবলিশ)\n\n"
                "🤖 সময় হলে বট নিজে থেকেই পাবলিশ করে দেবে — অ্যাডমিন প্যানেলের <b>⏰ শিডিউল</b> ট্যাব থেকে "
                "চাইলে টাইম বদলাতে / এখনই পাবলিশ / বাতিল করতে পারবেন।")
    else:
        body = (f"⏰ <b>শিডিউল কনফার্মড! (কিউতে #{pos})</b>\n\n🎬 <b>{data['title']} [{', '.join(_post_quals(data))}]</b>\n"
                f"⚙️ {act_txt} • ⏱️ আগে শিডিউল করা মুভি পাবলিশ হওয়ার <b>{minutes} মিনিট পরে</b> এটার কাউন্টডাউন শুরু হবে "
                "(সিরিয়াল কিউ — আগেরটা হয়ে তারপর হবে)\n\n🤖 অ্যাডমিন প্যানেলের <b>⏰ শিডিউল</b> ট্যাব থেকে সব শিডিউল দেখা ও কন্ট্রোল করা যায়।")
    await safe_edit(c, body, alert="⏰ শিডিউল সেট হয়েছে!")

# 📤 শিডিউল পাবলিশের আসল কাজ — এখনই-পাবলিশের (action_new_broadcast/action_log_only) মতোই:
# মুভি DB-তে → রিলিজ-অ্যালার্ট + রিকোয়েস্ট-অ্যালার্ট → লগ পোস্ট → (ব্রডকাস্ট হলে) ব্রডকাস্ট-কিউ
async def _publish_upload_session(data: dict, selected_cats: list, action: str, admin_id: int):
    try:
        files = _sorted_upload_files(data.get("files") or [{"file_id": data.get("file_id"), "file_type": data.get("file_type"), "quality": data.get("quality") or "HD"}])
        await _mark_new_ep_if_existing(data["title"])
        movie_id = None
        for f in files:
            doc = {"title": data["title"], "quality": f.get("quality") or "HD", "photo_id": data.get("photo_id"), "file_id": f["file_id"], "file_type": f["file_type"], "year": data.get("year", "N/A"), "categories": selected_cats, "clicks": 0, "views": 0, "created_at": datetime.datetime.utcnow()}
            mid = (await db.movies.insert_one(doc)).inserted_id
            if movie_id is None: movie_id = mid
        try: await notify_alert_users(data["title"], str(movie_id) if movie_id else None)
        except Exception as _ae: print(f"alert hook error: {_ae}")
        try: await notify_requesters_on_upload(data, str(movie_id) if movie_id else None)
        except Exception as _re: print(f"requester hook error: {_re}")
        ok, err = await send_log_post(data, selected_cats, str(movie_id))
        if action == "bcast":
            await broadcast_queue.put({"data": data, "selected_cats": selected_cats, "admin_id": admin_id, "movie_id": str(movie_id)})
        return ok, err, (str(movie_id) if movie_id else None)
    except Exception as e:
        print(f"⚠️ scheduled publish error: {e}")
        return False, str(e), None

# 📤 একটা শিডিউল-আইটেম পাবলিশ (ওয়ার্কার + অ্যাডমিন-প্যানেলের "এখনই পাবলিশ" — দুই জায়গা থেকেই ডাকা হয়)।
# পাবলিশ হলে পরের অপেক্ষমাণ আইটেমের কাউন্টডাউন নতুন করে শুরু হয় (সিরিয়াল কিউ)।
async def _sched_publish_item(item: dict):
    ok, err, mid = await _publish_upload_session(item.get("data") or {}, item.get("selected_cats") or [], item.get("action") or "bcast", item.get("admin_id") or OWNER_ID)
    await db.scheduled_posts.update_one({"_id": item["_id"]}, {"$set": {"status": "published", "published_at": datetime.datetime.utcnow(), "movie_id": mid, "log_ok": bool(ok)}})
    try:
        note = "📝 লগ পোস্ট হয়েছে ✅" if ok else f"⚠️ লগ পোস্ট ব্যর্থ: {err}"
        act = "🚀 ব্রডকাস্ট + লগ" if (item.get("action") or "bcast") == "bcast" else "📝 শুধু লগ"
        await bot.send_message(int(item.get("admin_id") or OWNER_ID),
            f"⏰ <b>শিডিউল পাবলিশ হয়েছে!</b>\n\n🎬 <b>{item.get('title')}</b>\n⚙️ {act}\n{note}", parse_mode="HTML")
    except Exception: pass
    # 🎯 সিরিয়াল কিউ: পরের অপেক্ষমাণ আইটেমের কাউন্টডাউন এখনই থেকে শুরু (নতুন করে গোনা)
    try:
        nxt = await db.scheduled_posts.find_one({"status": "waiting", "publish_at": None}, sort=[("created_at", 1)])
        if nxt:
            await db.scheduled_posts.update_one({"_id": nxt["_id"]}, {"$set": {"publish_at": datetime.datetime.utcnow() + datetime.timedelta(minutes=int(nxt.get("minutes") or 30))}})
    except Exception: pass
    return ok, err

async def schedule_worker():
    """⏰ শিডিউল-কিউ ওয়ার্কার: প্রতি ১৫ সেকেন্ডে চেক — সময় হলেই পাবলিশ (লগ/ব্রডকাস্ট যেভাবে সেট)।
    শিডিউল DB-তে থাকে, তাই বট রিস্টার্ট হলেও কাজ চালিয়ে যায়।
    🧹 মালিকের নতুন নির্দেশ (স্ক্রিনশট-২): শিডিউল করা/পাবলিশ হওয়া পোস্টের রেকর্ড **৭ দিন পর নিজে নিজে
    অটো-ডিলিট** — লিস্টে জমাট বাঁধবে না, প্রতি ৭ দিনে ফ্রেশ হয়।"""
    _last_clean = 0.0
    while True:
        try:
            now = datetime.datetime.utcnow()
            head = await db.scheduled_posts.find_one({"status": "waiting", "publish_at": {"$ne": None, "$lte": now}}, sort=[("created_at", 1)])
            if head:
                await _sched_publish_item(head)
            # 🧹 ৭-দিন অটো-ক্লিন (ঘণ্টায় একবার চেক — সার্ভারে চাপ কমাতে)
            if time.time() - _last_clean > 3600:
                _last_clean = time.time()
                _old = now - datetime.timedelta(days=7)
                _r = await db.scheduled_posts.delete_many({"created_at": {"$lt": _old}})
                if _r.deleted_count:
                    print(f"🧹 শিডিউল-ক্লিন: ৭ দিনের পুরনো {_r.deleted_count}টা শিডিউল-রেকর্ড অটো-ডিলিট")
        except Exception as e:
            print(f"⚠️ schedule worker error: {e}")
        await asyncio.sleep(15)

async def run_movie_broadcast(data, selected_cats, admin_id, movie_id=None):
    bcast_success = 0
    # 📢 মালিকের নতুন নির্দেশ (ব্রডকাস্ট-ম্যানেজার): কোন ইউজারের চ্যাটে কোন মেসেজ গেল — রেকর্ড হবে,
    # যাতে অ্যাডমিন প্যানেলের "ব্রডকাস্ট" ট্যাব থেকে এডিট/ডিলিট করলে সব ইউজারের চ্যাটেও হয়
    bcast_delivered = []
    bcast_attempted = 0
    tg_cfg = await db.settings.find_one({"id": "tg_link"})
    tg_link = tg_cfg.get("url", "https://t.me/addlist/MwbWNafSFK4yZjhl") if tg_cfg else "https://t.me/addlist/MwbWNafSFK4yZjhl"
    link_18 = "https://t.me/+W5V9-mn08jMyYTE1"
    # ✅ ডিপ-লিংক: ইউজার Watch Now চাপলে ওয়েব অ্যাপ খুলে সরাসরি এই মুভির ডাউনলোড পেজ দেখাবে
    # (APP_URL সেট না থাকলে WebApp বাটন কাজ করে না, তাই সাধারণ url বাটনে ফলব্যাক)
    if APP_URL and movie_id:
        watch_row = [types.InlineKeyboardButton(text="🎬 Watch Now", web_app=types.WebAppInfo(url=f"{APP_URL}?open={movie_id}"))]
    else:
        watch_row = [types.InlineKeyboardButton(text="🎬 Watch Now", url=f"https://t.me/{BOT_USERNAME}?start=new")]
    bcast_kb = [
        watch_row, 
        [types.InlineKeyboardButton(text="📥 ডাউনলোড কিভাবে করবেন", url="https://t.me/SakibMovieBox/62")],
        [types.InlineKeyboardButton(text="🚀 Join Channel", url=tg_link)],
        [types.InlineKeyboardButton(text="🔴 18+ Channel", url=link_18)],
        [types.InlineKeyboardButton(text="📝 Request Movie", url="https://t.me/requestmoviebox")],
        
    ]
    bcast_markup = types.InlineKeyboardMarkup(inline_keyboard=bcast_kb)
    quals = _post_quals(data)
    q_label = "Episodes" if _is_series_quals(quals) else "Quality"
    q_text = (str(data.get("ep_range")) + " (সম্পূর্ণ)") if data.get("ep_range") else ", ".join(str(q) for q in quals)  # 🆕 সিরিজ-মোডে "EP 1-10" রেঞ্জ
    # 🆕 মালিকের ১১শ রাউন্ড (স্ক্রিনশট-১): লক-এন্ড-পোস্টের চ্যানেল-ক্যাপশন থেকে "📅 Year" লাইন বাদ —
    # এই ফ্লোতে মালিক সাল দেন না, তাই "Year: N/A" এসে পোস্ট নোংরা হত; এখন আর ইয়ার-লাইন যাবেই না
    bcast_text = f"🆕 <b>New Movie Alert!</b>\n\n🎬 <b>{data['title']}</b>\n📺 {q_label}: <b>{q_text}</b>\n\n👇 এখনই দেখুন!"
    
    now = datetime.datetime.utcnow()
    # 📢 ব্রডকাস্ট মেসেজ অটো-ডিলিট (অ্যাডমিন /setbcastdel দিয়ে কন্ট্রোল করতে পারবে, 0 = অফ)
    # ⏳ মালিকের ৭ম রাউন্ড: ডিফল্ট এখন ২৪ ঘণ্টা — "২৪ ঘণ্টা পার হইলেই এগুলো অটো-ডিলিট, ইউজারের বট ক্লিন থাকবে"
    bd_cfg = await db.settings.find_one({"id": "bcast_del"})
    bcast_hours = bd_cfg.get("value", 24) if bd_cfg else 24
    delete_at = now + datetime.timedelta(hours=bcast_hours) if bcast_hours > 0 else None
    
    # 🆗 পোস্টার ছাড়া আপলোড হলে ব্রডকাস্ট ছবির বদলে টেক্সট মেসেজ হিসেবে যাবে
    has_poster = bool(data.get("photo_id"))

    async for u in db.users.find():
        try:
            bcast_attempted += 1
            if has_poster:
                sent_msg = await bot.send_photo(u['user_id'], photo=data["photo_id"], caption=bcast_text, reply_markup=bcast_markup, parse_mode="HTML")
            else:
                sent_msg = await bot.send_message(u['user_id'], bcast_text, reply_markup=bcast_markup, parse_mode="HTML")
            if delete_at:
                await db.auto_delete.insert_one({"chat_id": u['user_id'], "message_id": sent_msg.message_id, "delete_at": delete_at})
            if getattr(sent_msg, "message_id", None):
                bcast_delivered.append({"u": u['user_id'], "m": sent_msg.message_id})
            bcast_success += 1
            await asyncio.sleep(0.05) # ১ লাখ ইউজারের জন্য স্পিড বাড়ানো হয়েছে
        except TelegramRetryAfter as e:
            # টেলিগ্রাম যদি বল কিছুক্ষন অপেক্ষা করতে, তাহলে অপেক্ষা করবে
            await asyncio.sleep(e.retry_after + 1)
            try:
                if has_poster:
                    sent_msg = await bot.send_photo(u['user_id'], photo=data["photo_id"], caption=bcast_text, reply_markup=bcast_markup, parse_mode="HTML")
                else:
                    sent_msg = await bot.send_message(u['user_id'], bcast_text, reply_markup=bcast_markup, parse_mode="HTML")
                if delete_at:
                    await db.auto_delete.insert_one({"chat_id": u['user_id'], "message_id": sent_msg.message_id, "delete_at": delete_at})
                if getattr(sent_msg, "message_id", None):
                    bcast_delivered.append({"u": u['user_id'], "m": sent_msg.message_id})
                bcast_success += 1
            except: pass
        except: pass
        
    try:
        del_note = f"\n⏳ নোটিফিকেশনগুলো <b>{bcast_hours} ঘণ্টা</b> পর অটো-ডিলিট হবে।" if bcast_hours > 0 else ""
        await bot.send_message(admin_id, f"✅ <b>{data['title']}</b> এর ব্রডকাস্ট শেষ!\n\nসফলভাবে পাঠানো হয়েছে: <b>{bcast_success}</b> জনকে।{del_note}", parse_mode="HTML")
    except: pass

    # 📢 মালিকের নতুন নির্দেশ (ব্রডকাস্ট-ম্যানেজার): প্রতিটা ব্রডকাস্ট রেকর্ড হবে —
    # অ্যাডমিন প্যানেলের "ব্রডকাস্ট" ট্যাব থেকে দেখা / এডিট / সব-ইউজার-থেকে-ডিলিট করা যাবে।
    # • যে ইউজারের কাছে পোস্ট যায়নি (ব্লক/বন্ধ) তার কপি-রেকর্ড থাকবে না → প্যানেলের লিস্টেও থাকবে না
    # • bcast_del ঘণ্টা (ডিফল্ট ২৪) পর ইউজারের চ্যাট থেকে মেসেজ অটো-ডিলিট হলে রেকর্ডও auto-purge হবে
    try:
        await db.broadcasts.insert_one({
            "created_at": now, "admin_id": admin_id, "btype": "movie",
            "title": str(data.get("title") or ""), "content_type": "photo" if has_poster else "text",
            "file_id": (data.get("photo_id") if has_poster else None), "caption": bcast_text,
            "total": bcast_attempted, "success": bcast_success, "failed": max(0, bcast_attempted - bcast_success),
            "delivered": bcast_delivered, "expires_at": delete_at})
    except Exception as _be:
        print(f"⚠️ broadcast record error: {_be}")

    # 🎉 মালিকের ১১শ রাউন্ড (স্ক্রিনশট-৮): রিকোয়েস্ট-ম্যাচিং + নোটিফায়ার —
    # ইউজার মুভি রিকোয়েস্ট করেছিল, সেটা এখন আপলোড হয়ে গেলে রিকোয়েস্টকারীরা অটোমেটিকই
    # "আপনার মুভিটা আপলোড হয়ে গেছে" মেসেজ + মুভি-পোস্ট (পোস্টার + Watch Now) পাবে।
    await notify_requesters_on_upload(data, movie_id)

def _norm_req_title(t: str) -> str:
    """রিকোয়েস্ট-ম্যাচিংয়ের জন্য টাইটেল নরমালাইজ — ছোট-হাতর, জিনিস/স্পেস/চিহ্ন বাদ (Salaar == salaar 2023)"""
    try:
        return re.sub(r"[^a-z0-9\u0980-\u09ff]+", "", str(t or "").lower())
    except Exception:
        return str(t or "").lower().strip()

# 🧠 মালিকের নতুন নির্দেশ (স্ক্রিনশট-১ ফিক্স — Jenny/Baahubali কেস): আগের সাবস্ট্রিং-ম্যাচে
# "baahubalihindi2015" ↔ "baahubali...2015...hindi..." মিলত না → অ্যালার্ট যেত না।
# এখন টোকেন-ভিত্তিক স্মার্ট-ম্যাচ: নামের শব্দগুলো ফুল-টাইটেলের শব্দের সাথে মিলবে,
# বানান-ভুল সহনীয় (bahubali ≈ baahubali), ভাষা/কোয়ালিটি-জাতীয় শব্দ মানা হয় না।
_REQ_SOFT_WORDS = {"hindi", "dubbed", "dub", "tamil", "telugu", "english", "bangla", "bengali", "movie",
                   "film", "full", "hd", "hdrip", "webseries", "series", "part", "audio", "dual", "org",
                   "print", "rip", "webrip", "webdl", "cut", "the", "and"}

def _req_tokens(t: str):
    """🔎 টাইটেল → টোকেন-লিস্ট — 'Baahubali Hindi (2015)' → ['baahubali','hindi','2015']"""
    try:
        return re.findall(r"[a-z0-9\u0980-\u09ff]+", str(t or "").lower())
    except Exception:
        return []

def _tok_fuzzy(a: str, b: str) -> bool:
    """দুই টোকেন একই শব্দ কি না — হুবহু / প্রিফিক্স / বানান-ভুল (fuzzy ≥ ০.৮৪): bahubali ≈ baahubali"""
    if not a or not b: return False
    if a == b: return True
    if len(a) >= 4 and len(b) >= 4 and (a.startswith(b) or b.startswith(a)): return True
    if min(len(a), len(b)) >= 5:
        try: return difflib.SequenceMatcher(None, a, b).ratio() >= 0.84
        except Exception: return False
    return False

def req_title_match(rtitle: str, ryear: str, utitle: str) -> bool:
    """🧠 ইউজারের ছোট/ভুল-লেখা রিকোয়েস্ট-নাম আপলোড করা ফুল-টাইটেলের সাথে মিলে কি না:
    • রিকোয়েস্টের নাম-শব্দগুলো (৪+ অক্ষর, ভাষা/মুভি-শব্দ বাদ) ফুল-টাইটেলের শব্দের সাথে মিলতে হবে
    • প্রথম শব্দটা (মুভির নাম) যত ছোটই হোক বাধ্যতামূলক মিলবে
    • বানান-ভুল সহনীয়; দুদিকেই সাল থাকলে সালও মিলতে হবে (Baahubali 2015 ≠ Baahubali 2 2017)"""
    rt, ut = _req_tokens(rtitle), _req_tokens(utitle)
    if not rt or not ut: return False
    ry = {x for x in rt if x.isdigit() and len(x) == 4}
    uy = {x for x in ut if x.isdigit() and len(x) == 4}
    if ry and uy and not (ry & uy): return False
    need = [x for i, x in enumerate(rt)
            if not x.isdigit() and x not in _REQ_SOFT_WORDS and (len(x) >= 4 or i == 0)]
    if not need:  # শুধু সাল/সফট-শব্দ লেখা হলে — পুরনো নরমালাইজড-সাবস্ট্রিং নিয়ম ফলব্যাক
        n, u = _norm_req_title(rtitle), _norm_req_title(utitle)
        return bool(n and u and (n == u or (len(n) >= 4 and n in u) or (len(u) >= 4 and u in n)))
    return all(any(_tok_fuzzy(x, y) for y in ut) for x in need)

async def find_movie_match_for_request(rtitle: str, ryear: str = ""):
    """🧠 রিকোয়েস্ট-নামের সাথে সবচেয়ে নতুন মিলে-যাওয়া মুভি (সর্বশেষ ৪০০টার ভেতরে খোঁজা) — পেলে ফুল-ডক"""
    try:
        cand = await db.movies.find({}, {"title": 1, "photo_id": 1}).sort("created_at", -1).limit(400).to_list(400)
        for m in cand:
            if req_title_match(rtitle, ryear, m.get("title") or ""):
                return m
    except Exception as e:
        print(f"⚠️ movie-match error: {e}")
    return None

async def _send_request_alert(uid: int, mdoc: dict):
    """📩 একজন রিকোয়েস্টকারীকে মেনশন+পোস্টারসহ অ্যালার্ট — তিন জায়গা থেকেই ডাকা হয়:
    ① মুভি আপলোড হলে ② রিকোয়েস্ট করার সময়ই মুভি আগে থেকে থাকলে (অটো-ক্যাপচার)
    ③ অ্যাডমিন প্যানেলে রিকোয়েস্টে ডান চাপলে। মেসেজে ইউজারের @username মেনশন + সেম আপলোড করা
    পোস্টার + ফুল-টাইটেল। 'খুলে দেখুন' চাপলে মুভি-কার্ড যাবে + নোটিফিকেশন ও মুভি-কার্ড দুটোই
    অ্যাডমিন-প্যানেলে সেট করা সেকেন্ড পরে অটো-ডিলিট (req_del_sec, ডিফল্ট ১৫ — reqview হ্যান্ডলার);
    না খুললে মেসেজ চ্যাটেই থাকবে (মালিকের নির্দেশ)।"""
    try:
        if not uid or not mdoc: return None
        mid = str(mdoc.get("_id") or "")
        if not mid: return None
        urow = None
        try: urow = await db.users.find_one({"user_id": uid}, {"username": 1, "first_name": 1})
        except Exception: urow = None
        # 🏷️ @username থাকলে সেটাই মেনশন, না থাকলে tg://user?id= টেক্সট-মেনশন; <>& এস্কেপড
        _uname = str((urow or {}).get("username") or "").strip().lstrip("@")
        _fname = str((urow or {}).get("first_name") or "User").strip() or "User"
        if _uname:
            _mention = f"<b>@{html.escape(_uname)}</b>"
        else:
            _mention = f'<a href="tg://user?id={uid}"><b>{html.escape(_fname)}</b></a>'
        _title_safe = html.escape(str(mdoc.get("title") or "Movie"))
        notif = (f"🎉 {_mention}, <b>আপনি যে মুভিটা চেয়েছিলেন সেটা আপলোড করা হয়েছে!</b>\n\n"
                 f"🎬 <b>{_title_safe}</b> অলরেডি আমাদের সার্ভারে দেওয়া হয়েছে ✅ — এখনই নিয়ে নিন!\n"
                 f"👇 নিচের বাটনে ক্লিক করে খুলে দেখুন।")
        kb = types.InlineKeyboardMarkup(inline_keyboard=[])
        # 🆕 মালিকের নতুন নির্দেশ: রিকোয়েস্ট-নোটিফিকেশনে সরাসরি "🟢 Watch Now" বাটন **থাকবে না** —
        # শুধু "👁️ খুলে দেখুন" (চোখের আইকন) চাপলেই মুভি-কার্ড (পোস্টার + Watch Now) চলে আসবে;
        # ইউজার না খুললে কিছুই অটো-ডিলিট হবে না।
        kb.inline_keyboard.append([types.InlineKeyboardButton(text="👁️ খুলে দেখুন", callback_data=f"reqview:{mid}")])
        kb.inline_keyboard.append([types.InlineKeyboardButton(text="🚀 Join Channel", url=MAIN_CHANNEL_URL)])
        if mdoc.get("photo_id"):
            return await bot.send_photo(uid, photo=mdoc["photo_id"], caption=notif, parse_mode="HTML", reply_markup=kb)
        return await bot.send_message(uid, notif, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
    except Exception:
        return None

async def notify_requesters_on_upload(data: dict, movie_id: str | None):
    """📩 আপলোড শেষ হলে পেন্ডিং রিকোয়েস্টগুলোর সাথে টাইটেল-ম্যাচ করে রিকোয়েস্টকারীদের খবর দেওয়া।
    🆕 মালিকের নতুন নির্দেশ (স্ক্রিনশট-১ ফিক্স — Jenny/Baahubali কেস):
    • ম্যাচিং এখন টোকেন-ভিত্তিক + বানান-ভুল সহনীয় — "Baahubali Hindi (2015)" মিলবে
      "Baahubali (2015) Hindi Dubbed Full Movie"-এর সাথে (আগের সাবস্ট্রিং-নিয়মে মিলত না → অ্যালার্ট যেত না)
    • ম্যাচ হলে রিকোয়েস্টের ছোট-ভাঙা নাম **নিজে থেকে বদলে** আপলোড করা ফুল-টাইটেল বসে যায় —
      মিনি-অ্যাপ লিস্টেও ফুল-নাম + সেম আপলোড করা পোস্টার দেখাবে
    • ইউজারের @username মেনশন + পোস্টারসহ অ্যালার্ট; 'খুলে দেখুন' চাপলে ১০ সেকেন্ডে অটো-ডিলিট,
      না খুললে মেসেজ চ্যাটেই থাকবে। বট START নেই এমন ইউজার বাদ (Forbidden সাইলেন্ট)।"""
    try:
        title = str(data.get("title") or "").strip()
        if not title: return
        if not movie_id:
            _m = await db.movies.find_one({"title": title}, {"title": 1, "photo_id": 1}, sort=[("created_at", -1)])
            if not _m: return
            mdoc = dict(_m)
            movie_id = str(_m["_id"])
        else:
            mdoc = await db.movies.find_one({"_id": ObjectId(movie_id)}, {"title": 1, "photo_id": 1}) or {}
        rows = await db.movie_requests.find({"status": "pending"}).sort("created_at", -1).limit(300).to_list(300)
        matched_ids = [r["_id"] for r in rows if req_title_match(r.get("title") or "", r.get("year") or "", title)]
        if not matched_ids: return
        matched = await db.movie_requests.find({"_id": {"$in": matched_ids}}).to_list(len(matched_ids))
        # 🏷️ ফুল-টাইটেল অটো-বদল (মালিকের নির্দেশ: "নিজে থেকে চেঞ্জ হয়ে পুরাটা চলে আসবে"):
        # রিকোয়েস্টের ছোট-নাম → আপলোড করা পুরো টাইটেল; সাল টাইটেলে এমনিতে থাকলে সাল-ফিল্ড খালি
        _full = str(mdoc.get("title") or title)
        for r in matched:
            upd = {"title": _full, "status": "done", "replied": True,
                   "replied_at": datetime.datetime.utcnow(), "movie_id": movie_id}
            _yr = str(r.get("year") or "")
            if _yr and _yr in _full: upd["year"] = ""
            try: await db.movie_requests.update_one({"_id": r["_id"]}, {"$set": upd})
            except Exception: pass
        seen_uids, notified = set(), 0
        for r in matched:
            uid = r.get("uid")
            if not uid or uid in seen_uids: continue
            seen_uids.add(uid)
            if await _send_request_alert(uid, mdoc): notified += 1
            await asyncio.sleep(0.05)
        print(f"📩 রিকোয়েস্ট-নোটিফায়ার: '{title}' → {len(matched_ids)} রিকোয়েস্ট ম্যাচ, {notified} জনকে খবর গেছে (ফুল-টাইটেল অটো-বদল)")
    except Exception as e:
        print(f"⚠️ notify_requesters_on_upload error: {e}")

# 👁️ রিকোয়েস্ট-নোটিফিকেশনের "খুলে দেখুন" (মালিকের নতুন নির্দেশ): ইউজার খুলে দেখলেই মুভি-কার্ড সাথে সাথে
# চলে আসবে, আর সেই মুহূর্ত থেকে টাইমার চালু — অ্যাডমিন-প্যানেলে সেট করা সেকেন্ড (req_del_sec, ডিফল্ট ১৫)
# পরে **নোটিফিকেশন + মুভি-কার্ড দুটোই** অটো-ডিলিট হয়ে চ্যাট একদম ক্লিন থাকবে।
# ইউজার যতক্ষণ না খুলে দেখবে, কোনো টাইমার চলবে না — নোটিফিকেশন চ্যাটেই থাকবে।
@dp.callback_query(F.data.startswith("reqview:"))
async def reqview_open_cb(c: types.CallbackQuery):
    movie_id = (c.data or "").split(":", 1)[1].strip()
    if not ObjectId.is_valid(movie_id):
        return await c.answer("⚠️ এই নোটিফিকেশনটা আর কাজ করছে না।", show_alert=True)
    if not c.message or not getattr(c.message, "message_id", None):
        return await c.answer("⚠️ মেসেজটা খুঁজে পাওয়া যাচ্ছে না।", show_alert=True)
    uid = c.message.chat.id
    mid = c.message.message_id
    # ⏱️ অটো-ডিলিট সময় অ্যাডমিন-প্যানেলের "গেট সেটিংস → সিস্টেম টাইমার" থেকে কন্ট্রোলযোগ্য
    # (req_del_sec — ৫ সেকেন্ড / ১০ / ১৫ / ৩০ / ১ মিনিট বা নিজের মতো; ডিফল্ট ১৫ সেকেন্ড)
    try:
        del_sec = int(await get_setting("req_del_sec", 15))
    except Exception:
        del_sec = 15
    del_sec = max(5, min(600, del_sec))
    _sec_bn = str(del_sec).translate(str.maketrans("0123456789", "০১২৩৪৫৬৭৮৯"))
    await c.answer(f"✅ খুলে দেখা হয়েছে! এখন {_sec_bn} সেকেন্ড পরে নোটিফিকেশন ও মুভি-কার্ড — দুটোই অটো-ডিলিট হবে।", show_alert=True)
    # 🎬 মুভি-কার্ড (পোস্টার + Watch Now) — ইউজার "দেখে ফেলছে", এরপর নোটিফিকেশনটার দরকার নেই
    card_msg_id = None
    try:
        mdoc = await db.movies.find_one({"_id": ObjectId(movie_id)})
        if mdoc:
            docs = await db.movies.find({"title": mdoc["title"]}).to_list(500)
            _quals = [str(d.get("quality") or "HD") for d in docs if d.get("quality")]
            card_text = (f"🎬 <b>{mdoc['title']}</b>\n📦 মোট ফাইল: {len(docs)}\n"
                         + (f"🎯 কোয়ালিটি/এপিসোড: {', '.join(dict.fromkeys(_quals))}\n\n" if _quals else "\n")
                         + f"👇 নিচের <b>Watch Now</b> বাটনে ক্লিক করে ভিডিওটি দেখুন:")
            card_kb = []
            if APP_URL:
                card_kb.append([types.InlineKeyboardButton(text="🟢 Watch Now", web_app=types.WebAppInfo(url=f"{APP_URL}?open={movie_id}"))])
            else:
                card_kb.append([types.InlineKeyboardButton(text="🟢 Watch Now", url=f"https://t.me/{BOT_USERNAME}?startapp={movie_id}")])
            card_kb.append([types.InlineKeyboardButton(text="🚀 Join Channel", url=MAIN_CHANNEL_URL)])
            card_markup = types.InlineKeyboardMarkup(inline_keyboard=card_kb)
            if mdoc.get("photo_id"):
                _card_sent = await bot.send_photo(uid, photo=mdoc["photo_id"], caption=card_text, parse_mode="HTML", reply_markup=card_markup)
            else:
                _card_sent = await bot.send_message(uid, card_text, parse_mode="HTML", reply_markup=card_markup, disable_web_page_preview=True)
            if getattr(_card_sent, "message_id", None):
                card_msg_id = _card_sent.message_id
            await db.movies.update_one({"_id": ObjectId(movie_id)}, {"$inc": {"clicks": 1}})
    except Exception as _ce:
        print(f"⚠️ reqview card error: {_ce}")
    # 🧹 নোটিফিকেশন + মুভি-কার্ড — দুটোই del_sec সেকেন্ড পরে অটো-ডিলিট (মালিকের নতুন নির্দেশ)
    try:
        await bot.edit_message_reply_markup(chat_id=uid, message_id=mid, reply_markup=types.InlineKeyboardMarkup(inline_keyboard=[]))
    except Exception:
        pass
    try:
        await _track_auto_delete(uid, mid, seconds=del_sec)
        if card_msg_id:
            await _track_auto_delete(uid, card_msg_id, seconds=del_sec)
    except Exception:
        pass

@dp.message(Command("cast"))
async def broadcast_prep(m: types.Message, state: FSMContext):
    if m.from_user.id not in admin_cache: return
    await state.set_state(AdminStates.waiting_for_bcast)
    await m.answer("📢 ব্রডকাস্ট মেসেজ পাঠান। (ভিডিও/ছবি/টেক্সট যেটা পাঠাবেন সেটাই হুবহু সবার কাছে যাবে, কোনো বাটন যুক্ত হবে না)\n\n⚠️ বাতিল করতে /cancel লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_bcast)
async def execute_broadcast(m: types.Message, state: FSMContext):
    if m.text and m.text.startswith("/"):
        await state.clear()
        await m.answer("⚠️ ব্রডকাস্ট বাতিল হয়েছে।", parse_mode="HTML")
        return
    if m.reply_to_message:
        await state.clear()
        await m.answer("⚠️ ব্রডকাস্ট বাতিল করা হয়েছে কারণ আপনি রিপ্লাই করেছেন!", parse_mode="HTML")
        return
    await state.clear()
    prog_msg = await m.answer("⏳ <b>Broadcast started in background...</b>", parse_mode="HTML")
    
    asyncio.create_task(run_manual_broadcast(m, prog_msg, m.from_user.id))

def _bcast_file_id(m):
    """📢 ব্রডকাস্ট-মেসেজের মিডিয়া file_id বের করা (প্যানেলের ব্রডকাস্ট-রেকর্ডে রাখার জন্য)"""
    try:
        t = m.content_type
        if t == "photo": return m.photo[-1].file_id
        if t == "video": return m.video.file_id
        if t == "animation": return m.animation.file_id
        if t == "document": return m.document.file_id
        if t == "audio": return m.audio.file_id
        if t == "video_note": return m.video_note.file_id
        if t == "voice": return m.voice.file_id
    except Exception:
        pass
    return None

async def run_manual_broadcast(m, prog_msg, admin_id):
    total_users = await db.users.count_documents({})
    success = 0
    blocked = 0
    # 📢 মালিকের নতুন নির্দেশ (ব্রডকাস্ট-ম্যানেজার): কোন ইউজারের চ্যাটে কোন কপি গেল — রেকর্ড হবে
    _delivered = []
    # ⏳ মালিকের ৭ম রাউন্ড: ম্যানুয়াল ব্রডকাস্টও ব্যবহারকারীর চ্যাটে চিরতরে থাকবে না —
    # প্রতিটা কপি-মেসেজ auto_delete-এ রেকর্ড হবে (ডিফল্ট ২৪ ঘণ্টা, /setbcastdel দিয়ে কন্ট্রোলযোগ্য) —
    # auto_delete_worker সময় হলেই মুছে দেবে, ইউজারের বট-চ্যাট সবসময় ক্লিন থাকবে।
    bd_cfg = await db.settings.find_one({"id": "bcast_del"})
    bcast_hours = bd_cfg.get("value", 24) if bd_cfg else 24
    _del_at = datetime.datetime.utcnow() + datetime.timedelta(hours=bcast_hours) if bcast_hours > 0 else None
    async for u in db.users.find():
        try:
            _copied = await m.copy_to(chat_id=u['user_id'])
            # 📝 copy_to MessageId ফেরত দেয় — ওই message_id-টাই ২৪ ঘণ্টা পরে ডিলিট হবে
            if _del_at and getattr(_copied, "message_id", None):
                await db.auto_delete.insert_one({"chat_id": u['user_id'], "message_id": _copied.message_id, "delete_at": _del_at})
            if getattr(_copied, "message_id", None):
                _delivered.append({"u": u['user_id'], "m": _copied.message_id})
            success += 1
            await asyncio.sleep(0.05)
        except:
            blocked += 1

    # 📢 মালিকের নতুন নির্দেশ: ম্যানুয়াল ব্রডকাস্টও রেকর্ড হবে — অ্যাডমিন প্যানেলের "ব্রডকাস্ট" ট্যাব থেকে
    # এডিট / সব-ইউজার-থেকে-ডিলিট করা যাবে। যে ইউজারের কাছে যায়নি তার কপি-রেকর্ড থাকবে না।
    try:
        await db.broadcasts.insert_one({
            "created_at": datetime.datetime.utcnow(), "admin_id": admin_id, "btype": "manual",
            "title": "📢 ম্যানুয়াল ব্রডকাস্ট", "content_type": str(m.content_type or "text"),
            "file_id": _bcast_file_id(m), "caption": (m.caption or m.text or ""),
            "total": total_users, "success": success, "failed": blocked,
            "delivered": _delivered, "expires_at": _del_at})
    except Exception as _be:
        print(f"⚠️ broadcast record error: {_be}")

    stats_text = f"✅ <b>Broadcast Complete!</b>\n\n👥 Total Users: <b>{total_users}</b>\n✅ Successful: <b>{success}</b>\n🚫 Blocked Users: <b>{blocked}</b>"
    if bcast_hours > 0:
        stats_text += f"\n⏳ মেসেজগুলো <b>{bcast_hours} ঘণ্টা</b> পর অটো-ডিলিট হবে।"
    try:
        await prog_msg.edit_text(stats_text, parse_mode="HTML")
    except:
        try: await bot.send_message(admin_id, stats_text, parse_mode="HTML")
        except: pass

@dp.callback_query(F.data.startswith("trx_"))
async def handle_trx_approval(c: types.CallbackQuery):
    if c.from_user.id not in admin_cache: return
    action = c.data.split("_")[1]; pay_id = c.data.split("_")[2]
    payment = await db.payments.find_one({"_id": ObjectId(pay_id)})
    if not payment or payment["status"] != "pending": return await c.answer("⚠️ প্রসেস করা হয়েছে!", show_alert=True)
    user_id = payment["user_id"]; days = payment["days"]
    try:
        _old_text = getattr(c.message, "text", None) or ""
        if action == "approve":
            now = datetime.datetime.utcnow(); user = await db.users.find_one({"user_id": user_id})
            current_vip = user.get("vip_until", now) if user else now
            if current_vip < now: current_vip = now
            await db.users.update_one({"user_id": user_id}, {"$set": {"vip_until": current_vip + datetime.timedelta(days=days)}})
            await db.payments.update_one({"_id": ObjectId(pay_id)}, {"$set": {"status": "approved"}})
            await safe_edit(c, _old_text + "\n\n✅ <b>অ্যাপ্রুভ!</b>", alert="✅ অ্যাপ্রুভ হয়েছে")
        else:
            await db.payments.update_one({"_id": ObjectId(pay_id)}, {"$set": {"status": "rejected"}})
            await safe_edit(c, _old_text + "\n\n❌ <b>রিজেক্ট!</b>", alert="❌ রিজেক্ট হয়েছে")
    except Exception as _e:
        try: await c.answer(f"⚠️ সমস্যা: {_e}", show_alert=True)
        except Exception: pass
# ==========================================
# 8. Web Admin Panel API & UI
# ==========================================
@app.get("/panel", response_class=HTMLResponse)
async def admin_panel_ui(request: Request, auth: bool = Depends(verify_admin)):
    html_code = r'''
    <!DOCTYPE html>
    <html lang="bn">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Movie Box — Admin Panel v2</title>
        <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.5.1/css/all.min.css">
        <style>
            :root { --bg:#0B0F1F; --card:#151B33; --card2:#10142A; --line:#232B4A; --txt:#C9D2F5; --mut:#8494b5;
                    --acc:#00E5A0; --acc2:#7C6CFF; --ok:#10b981; --warn:#f59e0b; --bad:#ef4444; --sky:#38bdf8; }
            * { margin:0; padding:0; box-sizing:border-box; }
            body { font-family:'Segoe UI',Tahoma,sans-serif; background:radial-gradient(1100px 500px at 85% -8%, rgba(124,108,255,.10), transparent 60%), radial-gradient(900px 500px at -8% 108%, rgba(56,189,248,.07), transparent 55%), var(--bg); color:var(--txt); min-height:100vh; }  /* 🎨 ইউনিক পলিশ: কর্নারে নরম ভায়োলেট-সায়ান গ্লো */
            tr:last-child td { border-bottom:none; } tr:hover td { background:rgba(124,108,255,.06); }
            /* 🛠 রিকোয়েস্ট-গ্রুপ কাউন্ট-ব্যাজ ("N বার") — মিনি-অ্যাপের মতোই সেম মুভি এক রো */
            .req-count-badge { display:inline-block; margin-left:8px; padding:2px 10px; border-radius:999px; font-size:11px; font-weight:800; background:linear-gradient(135deg,#7C6CFF,#5A3FE0); color:#fff; box-shadow:0 2px 8px rgba(124,108,255,.4); vertical-align:middle; }
            .topbar { position:sticky; top:0; z-index:100; background:rgba(11,15,31,.92); backdrop-filter:blur(10px);
                      border-bottom:1px solid var(--line); padding:14px 20px; display:flex; align-items:center; justify-content:space-between; gap:10px; flex-wrap:wrap; }
            .brand { font-size:20px; font-weight:900; background:linear-gradient(90deg,#00E5A0,#7C6CFF); -webkit-background-clip:text; -webkit-text-fill-color:transparent; display:flex; align-items:center; gap:8px; }
            .brand small { font-size:11px; color:var(--mut); -webkit-text-fill-color:var(--mut); font-weight:600; }
            .tabs { display:flex; gap:6px; flex-wrap:wrap; }
            .tab-btn { border:1px solid var(--line); background:var(--card); color:var(--mut); padding:9px 16px; border-radius:10px;
                       cursor:pointer; font-weight:700; font-size:13px; transition:.2s; }
            .tab-btn:hover { color:#fff; border-color:#33456e; }
            .tab-btn.active { background:linear-gradient(90deg,#00E5A0,#7C6CFF); color:#04121B; border-color:transparent; box-shadow:0 4px 14px rgba(0,229,160,.35); }
            main { max-width:1180px; margin:0 auto; padding:22px 16px 60px; }
            .sec { display:none; } .sec.active { display:block; animation:fadeIn .25s ease; }
            @keyframes fadeIn { from{opacity:0; transform:translateY(6px);} to{opacity:1; transform:none;} }
            h2.sec-title { font-size:17px; font-weight:800; color:#fff; margin:4px 0 14px; display:flex; align-items:center; gap:8px; }
            h2.sec-title i { color:var(--acc); }
            .grid { display:grid; gap:14px; }
            .g5 { grid-template-columns:repeat(auto-fit,minmax(180px,1fr)); }
            .g3 { grid-template-columns:repeat(auto-fit,minmax(260px,1fr)); }
            .g2 { grid-template-columns:repeat(auto-fit,minmax(300px,1fr)); }
            .card { background:var(--card); border:1px solid var(--line); border-radius:16px; padding:18px; }
            .card h3 { font-size:12px; color:var(--mut); text-transform:uppercase; letter-spacing:1px; margin-bottom:10px; display:flex; align-items:center; gap:8px; }
            .card .big { font-size:30px; font-weight:900; color:#fff; }
            .card .sub { font-size:12px; color:var(--mut); margin-top:6px; }
            .ic { width:34px; height:34px; border-radius:10px; display:flex; align-items:center; justify-content:center; font-size:15px; }
            .ic.blue { background:rgba(56,189,248,.15); color:var(--sky); } .ic.green { background:rgba(16,185,129,.15); color:var(--ok); }
            .ic.orange { background:rgba(245,158,11,.15); color:var(--warn); } .ic.red { background:rgba(239,68,68,.15); color:var(--bad); }
            .ic.pink { background:rgba(255,93,122,.15); color:#ff5d7a; }
            .stat-top { display:flex; align-items:center; justify-content:space-between; margin-bottom:8px; }
            /* Funnel */
            .funnel { display:flex; align-items:stretch; gap:10px; flex-wrap:wrap; }
            .f-step { flex:1; min-width:150px; background:var(--card2); border:1px solid var(--line); border-radius:14px; padding:14px; text-align:center; position:relative; }
            .f-step .num { font-size:26px; font-weight:900; color:#fff; }
            .f-step .lbl { font-size:12px; color:var(--mut); margin-top:4px; }
            .f-arrow { align-self:center; color:var(--mut); font-size:18px; }
            .f-bar { height:8px; border-radius:6px; background:#0e1729; overflow:hidden; margin-top:8px; }
            .f-bar > div { height:100%; border-radius:6px; background:linear-gradient(90deg,#00E5A0,#7C6CFF); transition:width .5s; }
            /* Tables */
            .tbl-wrap { background:var(--card); border:1px solid var(--line); border-radius:16px; overflow:auto; }
            table { width:100%; border-collapse:collapse; min-width:620px; }
            th { text-align:left; padding:13px 15px; font-size:11px; color:var(--mut); text-transform:uppercase; letter-spacing:1px; border-bottom:1px solid var(--line); }
            td { padding:12px 15px; font-size:13px; border-bottom:1px solid rgba(36,50,82,.5); color:var(--txt); }
            .badge { display:inline-block; padding:3px 10px; border-radius:20px; font-size:11px; font-weight:700; }
            .b-blue { background:rgba(56,189,248,.15); color:var(--sky); } .b-pink { background:rgba(255,93,122,.15); color:#ff5d7a; }
            .b-green { background:rgba(16,185,129,.15); color:var(--ok); } .b-red { background:rgba(239,68,68,.15); color:var(--bad); }
            .link-cell { max-width:280px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; color:var(--sky); font-size:12px; }
            .tail-badge { display:inline-block; background:var(--card2); border:1px solid var(--line); border-radius:6px; padding:1px 6px; font-size:10px; color:var(--acc2); font-family:Consolas,monospace; margin-left:6px; }
            /* Forms */
            .row { display:flex; gap:10px; flex-wrap:wrap; align-items:center; }
            input[type=text], input[type=number], select {
                background:#0e1729; border:1px solid var(--line); color:#fff; padding:10px 13px; border-radius:10px; font-size:13px; outline:none; }
            input:focus, select:focus { border-color:var(--acc); }
            .btn { border:none; cursor:pointer; font-weight:800; font-size:13px; padding:10px 16px; border-radius:10px; transition:.2s; color:#fff; }
            .btn-grad { background:linear-gradient(135deg,#7C6CFF,#5A3FE0); box-shadow:0 4px 14px rgba(124,108,255,.3); }
            .btn-grad:hover { transform:translateY(-1px); }
            .btn-ghost { background:var(--card2); border:1px solid var(--line); color:var(--txt); }
            .btn-ghost:hover { border-color:#33456e; }
            .btn-mini { padding:6px 11px; font-size:12px; border-radius:8px; }
            .btn-del { background:rgba(239,68,68,.15); color:var(--bad); border:1px solid rgba(239,68,68,.3); }
            /* 🏷️ ট্যাগ সিলেক্টর + টেবিল ব্যাজ (নতুন ফিচার): NEW/END সিলেক্টর Edit মোডালে, ব্যাজ টেবিলে */
            .tag-selector { display: flex; gap: 8px; flex-wrap: wrap; }
            .tag-opt { padding: 7px 15px; border-radius: 18px; border: 1px solid rgba(255,255,255,.14); background: rgba(255,255,255,.04); color: var(--mut); font-weight: 700; font-size: 12.5px; cursor: pointer; transition: all .15s ease; }
            .tag-opt:hover { border-color: #60a5fa; color: #fff; }
            .tag-opt.selected-new { background: #10b981; color: #fff; border-color: #10b981; box-shadow: 0 0 10px rgba(16,185,129,.4); }
            .tag-opt.selected-end { background: #f59e0b; color: #1e293b; border-color: #f59e0b; box-shadow: 0 0 10px rgba(245,158,11,.4); }
            .tag-opt.selected-off { background: rgba(255,255,255,.12); color: #fff; border-color: rgba(255,255,255,.3); }
            .table-tag { padding: 2px 8px; border-radius: 10px; font-size: 10.5px; font-weight: 800; margin-left: 6px; display: inline-block; }
            .table-tag.new { background: rgba(16,185,129,.2); color: #34d399; }
            .table-tag.end { background: rgba(245,158,11,.2); color: #fbbf24; }
            .btn-del:hover { background:var(--bad); color:#fff; }
            /* Link pool items */
            .pool-item { display:flex; align-items:center; justify-content:space-between; gap:10px; background:var(--card2);
                         border:1px solid var(--line); border-radius:12px; padding:10px 12px; margin-bottom:8px; }
            .pool-item .url { font-size:12px; color:var(--sky); word-break:break-all; }
            .pool-item .meta { font-size:11px; color:var(--mut); margin-top:3px; }
            .empty { text-align:center; padding:26px; color:var(--mut); font-size:13px; }
            /* Toggle switch */
            .switch { position:relative; display:inline-block; width:52px; height:28px; }
            .switch input { opacity:0; width:0; height:0; }
            .slider { position:absolute; cursor:pointer; inset:0; background:#243252; border-radius:28px; transition:.3s; }
            .slider:before { content:""; position:absolute; height:20px; width:20px; left:4px; top:4px; background:#8494b5; border-radius:50%; transition:.3s; }
            .switch input:checked + .slider { background:linear-gradient(90deg,#00E5A0,#7C6CFF); }
            .switch input:checked + .slider:before { transform:translateX(24px); background:#fff; }
            /* Range slider */
            input[type=range] { width:100%; accent-color:#7C6CFF; }
            .range-val { font-size:26px; font-weight:900; color:#fff; min-width:70px; text-align:center; background:var(--card2); border:1px solid var(--line); border-radius:12px; padding:6px 10px; }
            .note { font-size:12px; color:var(--mut); background:var(--card2); border:1px solid var(--line); border-radius:12px; padding:12px 14px; margin-top:12px; line-height:1.7; }
            .toast { position:fixed; bottom:20px; left:50%; transform:translateX(-50%) translateY(80px); background:#1a2540; color:#fff;
                     border:1px solid var(--line); padding:12px 20px; border-radius:12px; font-size:13px; font-weight:700; opacity:0; transition:.3s; z-index:999; box-shadow:0 8px 24px rgba(0,0,0,.4); }
            .toast.show { transform:translateX(-50%) translateY(0); opacity:1; }
            .toast.ok { border-color:rgba(16,185,129,.5); } .toast.err { border-color:rgba(239,68,68,.5); }
            @media (max-width:640px) { .tab-btn { padding:8px 12px; font-size:12px; } .card .big { font-size:24px; } }
        </style>
    </head>
    <body>
        <div class="topbar">
            <div class="brand"><i class="fa-solid fa-clapperboard"></i> Movie Box <small>ADMIN v2</small></div>
            <div class="tabs">
                <button class="tab-btn active" data-tab="overview" onclick="showTab('overview', this)"><i class="fa-solid fa-chart-pie"></i> ওভারভিউ</button>
                <button class="tab-btn" data-tab="live" onclick="showTab('live', this)"><i class="fa-solid fa-signal"></i> লাইভ স্ট্যাট</button>
                <button class="tab-btn" data-tab="manage" onclick="showTab('manage', this)"><i class="fa-solid fa-users-gear"></i> ম্যানেজমেন্ট</button>
                <button class="tab-btn" data-tab="ads" onclick="showTab('ads', this)"><i class="fa-solid fa-bullhorn"></i> অ্যাডস ম্যানেজার</button>
                <button class="tab-btn" data-tab="gate" onclick="showTab('gate', this)"><i class="fa-solid fa-shield-halved"></i> গেট সেটিংস</button>
                <button class="tab-btn" data-tab="schedule" onclick="showTab('schedule', this)"><i class="fa-solid fa-clock"></i> শিডিউল</button>
                <button class="tab-btn" data-tab="movies" onclick="showTab('movies', this)"><i class="fa-solid fa-film"></i> মুভি</button>
                <button class="tab-btn" data-tab="requests" onclick="showTab('requests', this)"><i class="fa-solid fa-envelope-open-text"></i> রিকোয়েস্ট</button>
                <button class="tab-btn" data-tab="broadcast" onclick="showTab('broadcast', this)"><i class="fa-solid fa-bullhorn"></i> ব্রডকাস্ট</button>
            </div>
        </div>
        <main>
            <!-- ═══════════════ 📊 OVERVIEW ═══════════════ -->
            <section id="sec-overview" class="sec active">
                <h2 class="sec-title"><i class="fa-solid fa-chart-pie"></i> লাইভ ওভারভিউ</h2>
                <div class="grid g5" style="margin-bottom:16px;">
                    <div class="card"><div class="stat-top"><h3>Total Users</h3><span class="ic blue"><i class="fa-solid fa-users"></i></span></div><div class="big" id="totalUsers">0</div></div>
                    <div class="card"><div class="stat-top"><h3>আজকের নতুন</h3><span class="ic green"><i class="fa-solid fa-user-plus"></i></span></div><div class="big" id="todayUsers">0</div></div>
                    <div class="card"><div class="stat-top"><h3>Total Views</h3><span class="ic orange"><i class="fa-solid fa-eye"></i></span></div><div class="big" id="totalClicks">0</div></div>
                    <div class="card"><div class="stat-top"><h3>আজকের Views</h3><span class="ic red"><i class="fa-solid fa-chart-line"></i></span></div><div class="big" id="todayClicks">0</div></div>
                    <div class="card"><div class="stat-top"><h3>মোট ডাউনলোড</h3><span class="ic blue"><i class="fa-solid fa-download"></i></span></div><div class="big" id="totalDownloads">0</div></div>
                    <div class="card"><div class="stat-top"><h3>লাইভ (১ মিনিট)</h3><span class="ic green"><i class="fa-solid fa-signal"></i></span></div><div class="big" id="activeUsers">0</div></div>
                </div>

                <h2 class="sec-title"><i class="fa-solid fa-filter"></i> অ্যাড গেট ফানেল — শেষ ৭ দিন (শুধু এই বটের কাউন্ট)</h2>
                <div class="card" style="margin-bottom:16px;">
                    <div class="funnel">
                        <div class="f-step"><div class="num" id="fStarts">0</div><div class="lbl">🎯 গেট খুলেছে (অ্যাড লিংক গেছে)</div><div class="f-bar"><div id="fStartsBar" style="width:100%"></div></div></div>
                        <div class="f-arrow"><i class="fa-solid fa-angles-right"></i></div>
                        <div class="f-step"><div class="num" id="fVerified">0</div><div class="lbl">✅ পুরো সময় দেখে ভেরিফাই</div><div class="f-bar"><div id="fVerifiedBar" style="width:0%"></div></div></div>
                        <div class="f-arrow"><i class="fa-solid fa-angles-right"></i></div>
                        <div class="f-step"><div class="num" id="fDelivered">0</div><div class="lbl">📥 ফাইল ডেলিভারি</div><div class="f-bar"><div id="fDeliveredBar" style="width:0%"></div></div></div>
                    </div>
                    <div class="row" style="margin-top:14px; gap:20px; flex-wrap:wrap;">
                        <span class="badge b-green" id="fComplete">কমপ্লিট: 0%</span>
                        <span class="badge b-red" id="fSuspect">সন্দেহজনক (বিকন ছাড়া): 0</span>
                        <span class="badge b-blue" id="fUnique">ইউনিক ইউজার (৭ দিন): 0</span>
                    </div>
                    <div class="note">💡 <b>কীভাবে পড়বেন:</b> এখানে শুধু <b>এই বটের</b> গেট-কাউন্ট দেখানো হয় (অ্যাপ/অন্য-জায়গার কাউন্ট মেশে না)। "গেট খুলেছে" = অ্যাড লিংক ওপেন হয়েছে (এটাই আপনার ইম্প্রেশনের সুযোগ)। "ভেরিফাই" = পুরো সময় অ্যাড পেজে ছিল (রিয়েল ইম্প্রেশন)। খুলেছে অনেক কিন্তু ভেরিফাই কম = ইউজার আগেই ফিরে আসছে (লিংক লোড ধীর বা কনটেন্ট দুর্বল)। খুলেছেই কম = গেটে পৌঁছানোর আগেই ইউজার ঝেড়ে যাচ্ছে। <b>🧹 ডাটা ৭ দিনের — প্রতি ৭ দিনে নিজে নিজে মুছে ফ্রেশ শুরু হয়।</b></div>
                </div>

                <h2 class="sec-title"><i class="fa-solid fa-link"></i> লিংক পারফরম্যান্স (শেষ ৭ দিন)</h2>
                <div class="tbl-wrap"><table><thead><tr><th>লিংক</th><th>টাইপ</th><th>খোলা হয়েছে</th><th>ভেরিফাই</th><th>রেট</th></tr></thead>
                <tbody id="linkTable"><tr><td colspan="5" class="empty">লোড হচ্ছে...</td></tr></tbody></table></div>
            </section>

            <!-- ═══════════════ 🛠 MANAGEMENT (মালিকের নতুন নির্দেশ — ইউজার-অ্যাক্টিভিটি রেকর্ড) ═══════════════
                 ওভারভিউ থেকে শিফট করা টপ-ভিউয়ার + রেফার/কয়েন-খরচ/VIP/অ্যাড-কয়েন/ডেইলি-বোনাস — সব আলাদা লেআউটে;
                 ১ দিনের রেকর্ড প্রতি দিন ফ্রেশ, ৭ দিনের রেকর্ড ৭ দিন পর অটো-ক্লিন হয়ে নতুন করে জমা হয় -->
            <section id="sec-manage" class="sec">
                <h2 class="sec-title"><i class="fa-solid fa-users-gear"></i> ম্যানেজমেন্ট — ইউজার-অ্যাক্টিভিটি রেকর্ড</h2>
                <div style="display:flex; gap:8px; margin:0 0 12px 0; flex-wrap:wrap;">
                    <button id="mATab1" class="btn btn-ghost" style="padding:6px 16px; font-weight:800;" onclick="actSwitch('1')">📅 ১ দিন</button>
                    <button id="mATab7" class="btn btn-ghost" style="padding:6px 16px; font-weight:800; background:linear-gradient(135deg,#6366F1,#8B5CF6); color:#fff;" onclick="actSwitch('7')">🗓️ ৭ দিন</button>
                </div>
                <div class="note" style="margin-bottom:14px;">🧹 <b>নিয়ম (মালিকের নির্দেশ):</b> <b>১ দিনের</b> রেকর্ড প্রতি দিন নতুন করে শুরু হয়; <b>৭ দিনের</b> রেকর্ড ৭ দিন পর নিজে নিজে অটো-ডিলিট হয়ে নতুন করে জমা হয়। কে কাকে ইনভাইট করলো ও কত পয়েন্ট পেলো, কে কোন মুভির কোয়ালিটিতে কয়েন খরচ করলো, কে VIP কিনলো, কে অ্যাড দেখে ৫-৫ কয়েন পেলো, কে ডেইলি-চেক-ইন দিলো — সব ইউজারের ফুল-নেম + @username সহ এখানে।</div>

                <h2 class="sec-title"><i class="fa-solid fa-user-clock"></i> কে কতটা অ্যাডেস দেখলো — টপ-ভিউয়ার</h2>
                <div style="display:flex; gap:8px; margin:0 0 10px 0;">
                    <button id="vTab1" class="btn btn-ghost" style="padding:6px 16px; font-weight:800;" onclick="viewerSwitch('1')">📅 ১ দিন</button>
                    <button id="vTab7" class="btn btn-ghost" style="padding:6px 16px; font-weight:800; background:linear-gradient(135deg,#6366F1,#8B5CF6); color:#fff;" onclick="viewerSwitch('7')">🗓️ ৭ দিন</button>
                </div>
                <div class="tbl-wrap" style="margin-bottom:16px;">
                    <table><thead><tr><th>#</th><th>ইউজার (ফুল-নেম / @username)</th><th>অ্যাড খুলেছে</th><th>পুরো দেখেছে</th><th>ভেরিফাই-রেট</th></tr></thead>
                    <tbody id="viewerTableBody"><tr><td colspan="5" class="empty">লোড হচ্ছে...</td></tr></tbody></table>
                </div>

                <div id="actWrap">
                <div class="grid g2" style="margin-bottom:14px;">
                    <div class="card">
                        <h3><i class="fa-solid fa-user-plus" style="color:#4ADE80"></i> 👥 রেফার-রেকর্ড (কে কাকে ইনভাইট করলো + পয়েন্ট)</h3>
                        <div class="tbl-wrap" style="box-shadow:none; border:none;">
                            <table><thead><tr><th>ইউজার</th><th>নতুন বন্ধু</th><th>পয়েন্ট</th><th>সময়</th></tr></thead>
                            <tbody id="actReferBody"><tr><td colspan="4" class="empty">লোড হচ্ছে...</td></tr></tbody></table>
                        </div>
                    </div>
                    <div class="card">
                        <h3><i class="fa-solid fa-coins" style="color:#FBBF24"></i> 🪙 কয়েন-খরচ (কোন মুভির কোয়ালিটি আনলক)</h3>
                        <div class="tbl-wrap" style="box-shadow:none; border:none;">
                            <table><thead><tr><th>ইউজার</th><th>মুভি</th><th>খরচ</th><th>সময়</th></tr></thead>
                            <tbody id="actCoinBody"><tr><td colspan="4" class="empty">লোড হচ্ছে...</td></tr></tbody></table>
                        </div>
                    </div>
                </div>
                <div class="grid g2" style="margin-bottom:14px;">
                    <div class="card">
                        <h3><i class="fa-solid fa-crown" style="color:#F59E0B"></i> 👑 VIP কে কিনলো</h3>
                        <div class="tbl-wrap" style="box-shadow:none; border:none;">
                            <table><thead><tr><th>ইউজার</th><th>প্ল্যান</th><th>খরচ</th><th>সময়</th></tr></thead>
                            <tbody id="actVipBody"><tr><td colspan="4" class="empty">লোড হচ্ছে...</td></tr></tbody></table>
                        </div>
                    </div>
                    <div class="card">
                        <h3><i class="fa-solid fa-tv" style="color:#D946EF"></i> 📺 অ্যাড দেখে কয়েন (৫-৫ পয়েন্ট)</h3>
                        <div class="tbl-wrap" style="box-shadow:none; border:none;">
                            <table><thead><tr><th>ইউজার</th><th>পয়েন্ট</th><th>সময়</th></tr></thead>
                            <tbody id="actAdcoinBody"><tr><td colspan="3" class="empty">লোড হচ্ছে...</td></tr></tbody></table>
                        </div>
                    </div>
                </div>
                <div class="grid g2">
                    <div class="card">
                        <h3><i class="fa-solid fa-gift" style="color:#60A5FA"></i> 📅 ডেইলি চেক-ইন (বোনাস নিল)</h3>
                        <div class="tbl-wrap" style="box-shadow:none; border:none;">
                            <table><thead><tr><th>ইউজার</th><th>পয়েন্ট</th><th>সময়</th></tr></thead>
                            <tbody id="actBonusBody"><tr><td colspan="3" class="empty">লোড হচ্ছে...</td></tr></tbody></table>
                        </div>
                    </div>
                    <div class="card">
                        <h3><i class="fa-solid fa-film" style="color:#34D399"></i> 🎬 অ্যাড দেখে মুভি আনলক (৪-অ্যাড নিয়ম)</h3>
                        <div class="tbl-wrap" style="box-shadow:none; border:none;">
                            <table><thead><tr><th>ইউজার</th><th>মুভি</th><th>সময়</th></tr></thead>
                            <tbody id="actAdUnlockBody"><tr><td colspan="3" class="empty">লোড হচ্ছে...</td></tr></tbody></table>
                        </div>
                    </div>
                </div>
                </div>
            </section>

            <!-- ═══════════════ 📢 ADS MANAGER ═══════════════ -->
            <section id="sec-ads" class="sec">
                <h2 class="sec-title"><i class="fa-solid fa-bullhorn"></i> অ্যাডস ম্যানেজার — নরমাল/অ্যাডাল্ট আলাদা পুল, প্যানেল থেকেই ফুল কন্ট্রোল</h2>
                <div class="grid g2">
                    <div class="card">
                        <h3><i class="fa-solid fa-tv" style="color:var(--sky)"></i> নরমাল ডাইরেক্ট লিংক পুল (<span id="normalCount">0</span>)</h3>
                        <div class="row" style="margin-bottom:12px;">
                            <input type="text" id="normalUrl" placeholder="https://... (Adsterra/Monetag direct link)" style="flex:1; min-width:180px;">
                            <button class="btn btn-grad" onclick="addLink('normal')"><i class="fa-solid fa-plus"></i> যোগ</button>
                        </div>
                        <div id="normalPool"><div class="empty">লোড হচ্ছে...</div></div>
                    </div>
                    <div class="card">
                        <h3><i class="fa-solid fa-fire" style="color:#ff5d7a"></i> অ্যাডাল্ট ডাইরেক্ট লিংক পুল (<span id="adultCount">0</span>)</h3>
                        <div class="row" style="margin-bottom:12px;">
                            <input type="text" id="adultUrl" placeholder="https://... (১৮+ মুভির জন্য)" style="flex:1; min-width:180px;">
                            <button class="btn btn-grad" onclick="addLink('adult')"><i class="fa-solid fa-plus"></i> যোগ</button>
                        </div>
                        <div id="adultPool"><div class="empty">লোড হচ্ছে...</div></div>
                    </div>
                </div>
                <!-- ═══ 🆕 মালিকের ১১শ রাউন্ড (স্ক্রিনশট-৬): দুই আলাদা অ্যাড-গেট — মনিটেক আর ডাইরেক্ট লিঙ্ক ═══ -->
                <div class="grid g2" style="margin-top:14px;">
                    <div class="card">
                        <h3><i class="fa-solid fa-tv" style="color:#D946EF"></i> মনিটেকের জন্য এই অ্যাডস — Rewarded Interstitial <span class="sub">(আলাদা গেট-১)</span></h3>
                        <div class="row" style="justify-content:space-between;">
                            <div><b style="font-size:14px;">মনিটেক গেট চালু</b><div class="sub">কোড (show_জোন) + মনিটেক ডাইরেক্ট লিঙ্ক একসাথে রোটেশনে ঘোরে</div></div>
                            <label class="switch"><input type="checkbox" id="monetagToggle" onchange="saveMonetagToggle(this.checked)"><span class="slider"></span></label>
                        </div>
                        <div class="row" style="margin-top:12px;">
                            <input type="text" id="monetagCodeInp" placeholder="Monetag Rewarded Interstitial — **পুরো <script ...> ট্যাগটা** পেস্ট করুন (ড্যাশবোর্ড → Get Code); শুধু জোন-নম্বর দিলে স্ট্যান্ডার্ড-ডোমেইন ব্যবহার হয় — অ্যাকাউন্টের SDK-ডোমেইন ভিন্ন হলে পুরো ট্যাগ-ই লাগবে" style="flex:1; min-width:220px;">
                            <button class="btn btn-grad" onclick="addMonetagCode()"><i class="fa-solid fa-plus"></i> কোড যোগ</button>
                        </div>
                        <div class="row" style="margin-top:8px;">
                            <input type="text" id="monetagLinkInp" placeholder="মনিটেক ডাইরেক্ট লিঙ্ক — https://..." style="flex:1; min-width:180px;">
                            <button class="btn btn-grad" onclick="addMonetagLink()"><i class="fa-solid fa-plus"></i> লিঙ্ক যোগ</button>
                        </div>
                        <div id="monetagPool" style="margin-top:10px;"><div class="empty">লোড হচ্ছে...</div></div>
                        <div class="note">💡 Monetag ড্যাশবোর্ড → Zones → Telegram MiniApp → Rewarded Interstitial-এর কোডটা এখানে দিন (শুধু জোন-নম্বর <b>10919497</b> বা <b>show_10919497</b> দিলেও চলবে; পুরো &lt;script&gt; ট্যাগ পেস্ট করলে সবচেয়ে নির্ভরযোগ্য)। যত খুশি কোড/লিঙ্ক যোগ দিন — রোটেশনে র‍্যান্ডমলি ঘুরবে; × চেপে মুছে ফেলাও যায়।</div>
                    </div>
                    <div class="card">
                        <h3><i class="fa-solid fa-link" style="color:var(--sky)"></i> ডাইরেক্ট লিঙ্কের জন্য এই অ্যাডস <span class="sub">(আলাদা গেট-২)</span></h3>
                        <div class="row" style="justify-content:space-between;">
                            <div><b style="font-size:14px;">ডাইরেক্ট-লিঙ্ক গেট চালু</b><div class="sub">উপরের নরমাল/অ্যাডাল্ট পুলের লিঙ্ক — ১০ সেকেন্ড away-গেট</div></div>
                            <label class="switch"><input type="checkbox" id="directGateToggle" onchange="saveDirectGateToggle(this.checked)"><span class="slider"></span></label>
                        </div>
                        <h3 style="margin-top:18px;"><i class="fa-solid fa-coins" style="color:#FBBF24"></i> আনলক-কয়েন সেটিং (মালিকের কন্ট্রোল)</h3>
                        <div class="row" style="margin-top:10px; flex-wrap:wrap; gap:10px;">
                            <div style="flex:1; min-width:150px;"><label style="font-size:12px; color:var(--mut);">🪙 প্রতি-কোয়ালিটি কয়েন (ডিফল্ট ১০)</label><input type="number" id="coinPerQualityInp" min="1" max="500" style="width:100%;"></div>
                            <div style="flex:1; min-width:150px;"><label style="font-size:12px; color:var(--mut);">📺 বিজ্ঞাপন-কয়েন (প্রতিবার, ডিফল্ট ৫)</label><input type="number" id="adcoinRewardInp" min="1" max="100" style="width:100%;"></div>
                            <div style="flex:1; min-width:150px;"><label style="font-size:12px; color:var(--mut);">📅 দিনে কতবার (ডিফল্ট ৩)</label><input type="number" id="adcoinDailyInp" min="1" max="20" style="width:100%;"></div>
                            <div style="flex:1; min-width:150px;"><label style="font-size:12px; color:var(--mut);">⏳ শেষে কুলডাউন-ঘণ্টা (ডিফল্ট ১২)</label><input type="number" id="adcoinCooldownInp" min="1" max="72" style="width:100%;"></div>
                        </div>
                        <div class="row" style="margin-top:12px;">
                            <button class="btn btn-grad" onclick="saveCoinCfg()"><i class="fa-solid fa-floppy-disk"></i> কয়েন-সেটিং সেভ</button>
                        </div>
                        <div class="note">🔓 <b>আনলক-নিয়ম (অটো):</b> ১-২ কোয়ালিটির মুভিতে 'বিজ্ঞাপন দেখে আনলক' অপশন বন্ধ — শুধু প্রতি-কোয়ালিটি কয়েন + বন্ধু-শেয়ার; ৩+ কোয়ালিটিতে অ্যাডস-অপশন অটো চালু। মুভি-ট্যাব → এডিটে প্রতি-মুভি ম্যানুয়াল সুইচও আছে (সবসময় চালু/বন্ধ)। 👥 বন্ধু-আনলক শুধু <b>নতুন</b> বন্ধুতে হয়; পুরনো বন্ধু ক্লিক করলে ইউজারকে বার্তা যায়।</div>
                    </div>
                </div>
            </section>

            <!-- ═══════════════ 🛡️ GATE SETTINGS ═══════════════ -->
            <section id="sec-gate" class="sec">
                <h2 class="sec-title"><i class="fa-solid fa-shield-halved"></i> গেট সেটিংস — অ্যাপের v5.3 সিস্টেমের বট-ভার্সন</h2>
                <div class="grid g2">
                    <div class="card">
                        <h3><i class="fa-solid fa-hourglass-half" style="color:var(--sky)"></i> ডাউনলোড গেট টাইম</h3>
                        <div class="row" style="margin-top:6px;">
                            <input type="range" id="adWaitRange" min="5" max="60" step="1" value="10" oninput="document.getElementById('adWaitVal').innerText=this.value+'s'">
                            <div class="range-val" id="adWaitVal">10s</div>
                        </div>
                        <div class="sub" style="margin-top:8px;">ডাউনলোড গেটে (বিজ্ঞাপন খুলুন → ফাইল ডেলিভারি) ইউজার কত সেকেন্ড অ্যাড পেজে থাকবে (৫–৬০ সেকেন্ড, ডিফল্ট ১০)। সার্ভার নিজেই টাইম যাচাই করে — PC/DevTools দিয়ে ফাঁকি অসম্ভব।</div>
                    </div>
                    <div class="card">
                        <h3><i class="fa-solid fa-clapperboard" style="color:var(--warn)"></i> Watch Now গেট টাইম</h3>
                        <div class="row" style="margin-top:6px;">
                            <input type="range" id="watchWaitRange" min="5" max="60" step="1" value="5" oninput="document.getElementById('watchWaitVal').innerText=this.value+'s'">
                            <div class="range-val" id="watchWaitVal">5s</div>
                        </div>
                        <div class="sub" style="margin-top:8px;">লগ-চ্যানেল/ব্রডকাস্ট পোস্টের <b>Watch Now</b> গেটে (ফাইলটি প্রস্তুত! → Watch Now) কত সেকেন্ড থাকতে হবে (৫–৬০)। ডিফল্ট ৫ সেকেন্ড — ডাউনলোড গেটের থেকে সম্পূর্ণ আলাদা, যেটাকে ইচ্ছা মতো ৫→১০ করা যাবে।</div>
                    </div>
                    <div class="card">
                        <h3><i class="fa-solid fa-layer-group" style="color:var(--ok)"></i> অ্যাড রাউন্ড (প্রতি ফাইলে)</h3>
                        <div class="row" style="margin-top:6px;">
                            <input type="range" id="adCountRange" min="1" max="5" step="1" value="1" oninput="document.getElementById('adCountVal').innerText=this.value+'টি'">
                            <div class="range-val" id="adCountVal">1টি</div>
                        </div>
                        <div class="sub" style="margin-top:8px;">একটা ফাইল পেতে কতটা অ্যাড দেখতে হবে (১–৫)। প্রতিটি রাউন্ডে fresh র‍্যান্ডম লিংক (একই লিংক পরপর দুইবার যায় না)।</div>
                    </div>
                </div>
                <div class="row" style="margin-top:16px;">
                    <button class="btn btn-grad" onclick="saveGate()"><i class="fa-solid fa-floppy-disk"></i> সেটিংস সেভ করুন</button>
                    <span class="sub" style="font-size:12px; color:var(--mut);">বট কমান্ড /setadwait, /setwatchwait, /setadcount-এর সাথে সিঙ্ক করা — যেকোনো জায়গা থেকে বদলান</span>
                </div>
                <!-- 🎬 সিরিজ পেজিনেশন (নতুন ফিচার): ডাউনলোড পপ-আপে প্রতি পেজে কতগুলো এপিসোড — অ্যাডমিন সেট করবেন -->
                <div class="row" style="margin-top:16px; align-items:center; gap:10px; flex-wrap:wrap;">
                    <label style="font-size:13px; font-weight:700;">🎬 সিরিজ পেজিনেশন — পপ-আপে প্রতি পেজে এপিসোড:</label>
                    <input type="number" id="seriesPerPageInput" min="1" max="50" value="10" style="width:80px; padding:8px 10px; border-radius:8px; border:1px solid rgba(255,255,255,.15); background:rgba(255,255,255,.05); color:#fff; font-weight:700; text-align:center;">
                    <button class="btn btn-grad" onclick="saveSeriesPerPage()" style="padding:8px 14px;"><i class="fa-solid fa-floppy-disk"></i> সেভ</button>
                    <span class="sub" style="font-size:12px; color:var(--mut);">১–৫০ (ডিফল্ট ১০)। বট কমান্ড /setseriespage-এর সাথে সিঙ্ক করা। ইউজাররা চিপ/তীর দিয়ে পেজ সুইচ করবে, ⇅ Latest/Oldest দিয়ে ক্রম বদলাবে।</span>
                </div>
                <!-- 🧭 ডিসপ্লে সেটিংস (নতুন — মালিকের নির্দেশ): ডাউনলোড লিস্টের ডিফল্ট ক্রম, কম্বাইন্ড-ফাইলের অবস্থান,
                     নতুন EP-তে ২৪ ঘণ্টার অটো-উল্টানো — সব অ্যাডমিনের হাতে -->
                <div class="row" style="margin-top:16px; align-items:center; gap:10px; flex-wrap:wrap;">
                    <label style="font-size:13px; font-weight:700;">🧭 ডিসপ্লে সেটিংস — ডাউনলোড লিস্টের ডিফল্ট ক্রম:</label>
                    <select id="defOrderSelect" style="padding:8px 10px; border-radius:8px; border:1px solid rgba(255,255,255,.15); background:rgba(255,255,255,.05); color:#fff; font-weight:700;">
                        <option value="old">Oldest first — ছোট→বড় (EP 1 → 10, 480p → 1080p)</option>
                        <option value="new">Newest first — বড়→ছোট (EP 10 → 1, 1080p → 480p)</option>
                    </select>
                </div>
                <div class="row" style="margin-top:10px; align-items:center; gap:10px; flex-wrap:wrap;">
                    <label style="font-size:13px; font-weight:700;">🎞 কম্বাইন্ড/কম্বো ফাইল (যেমন EP 121-128 Combo) থাকবে:</label>
                    <select id="comboPosSelect" style="padding:8px 10px; border-radius:8px; border:1px solid rgba(255,255,255,.15); background:rgba(255,255,255,.05); color:#fff; font-weight:700;">
                        <option value="bottom">সবার নিচে (ডিফল্ট)</option>
                        <option value="top">সবার উপরে</option>
                    </select>
                </div>
                <div class="row" style="margin-top:10px; align-items:center; gap:10px; flex-wrap:wrap;">
                    <label style="font-size:13px; font-weight:700;">⚡ নতুন EP দিলে ২৪ ঘণ্টার জন্য নতুন-আগে (Newest first) দেখানো:</label>
                    <button class="btn" id="autoFlipBtn" onclick="toggleAutoFlip()" style="padding:8px 14px;"></button>
                    <button class="btn btn-grad" onclick="saveDisplaySettings()" style="padding:8px 14px;"><i class="fa-solid fa-floppy-disk"></i> সেটিংস সেভ করুন</button>
                    <span class="sub" style="font-size:12px; color:var(--mut);">চালু থাকলে আগের সিরিজে নতুন এপিসোড যোগ হওয়ার ২৪ ঘণ্টা পর্যন্ত ওই সিরিজের লিস্ট নতুন-আগে দেখাবে (NEW-ট্যাগ এপিসোড সাথে সাথে চোখে পড়বে), তারপর আবার ডিফল্ট ক্রমে ফিরে যাবে। ইউজাররা ⇅ বাটনে যেকোনো সময় নিজের পছন্দমতো ক্রম বদলাতে পারবে।</span>
                </div>
                <!-- 🎧 অ্যাডমিন কন্টাক্ট (নতুন): অ্যাপের Request-এর পাশের 🎧 বাটনের ৪-অপশন মেনু এই ইউজারনেমে মেসেজ খোলে -->
                <div class="row" style="margin-top:16px; align-items:center; gap:10px; flex-wrap:wrap;">
                    <label style="font-size:13px; font-weight:700;">🎧 অ্যাডমিন কন্টাক্ট — সাপোর্ট-মেনুর ৪ অপশন যেখানে মেসেজ যাবে:</label>
                    <input type="text" id="adminContactInput" placeholder="@username বা বটের username" style="width:230px; padding:8px 10px; border-radius:8px; border:1px solid rgba(255,255,255,.15); background:rgba(255,255,255,.05); color:#fff; font-weight:700;">
                    <button class="btn btn-grad" onclick="saveAdminContact()" style="padding:8px 14px;"><i class="fa-solid fa-floppy-disk"></i> সেভ</button>
                    <span class="sub" style="font-size:12px; color:var(--mut);">বট কমান্ড /setcontact / /contactinfo-এর সাথে সিঙ্ক করা — নিজের টেলিগ্রাম ইউজারনেম বা লাইভ-চ্যাট বটের username দিতে পারেন</span>
                </div>
                <div class="note">🛡️ <b>সিস্টেমটা যেভাবে চলে (অ্যাপের মতো):</b> প্রতিটি ডাউনলোড ক্লিকে fresh গেট → সার্ভার র‍্যান্ডম লিংক দেয় → ইউজার অ্যাড পেজে থাকার সময় সার্ভারে জমা হয় (visibility + blur-বিকন, PC-তেও কাজ করে) → ফিরে এসে সার্ভার যাচাই করে → ভেরিফাইড গেট ছাড়া /api/send ফাইল দেয় না। গেটে কোনো টাইম-লিমিট নেই — যখন ভেরিফাই করবে তখনই। VIP ইউজার গেট-ফ্রি। আনলক ১৫ মিনিট valid — একবার ডেলিভারির পর গেট খরচ হয়ে যায় (রিপ্লে বন্ধ)।</div>

                <!-- 🆕 সিস্টেম টাইমার (মালিকের নতুন নির্দেশ): ৩টা অটো-ডিলিট টাইমার — সব এখান থেকে কন্ট্রোল -->
                <h2 class="sec-title" style="margin-top:24px;"><i class="fa-solid fa-stopwatch"></i> সিস্টেম টাইমার — অটো-ডিলিট কন্ট্রোল</h2>
                <div class="grid g2">
                    <div class="card">
                        <h3><i class="fa-solid fa-file-circle-xmark" style="color:var(--acc)"></i> ইউজারের মুভি-ফাইল অটো-ডিলিট</h3>
                        <div class="row" style="margin-top:6px; gap:10px;">
                            <select id="delMinSelect" style="padding:8px 10px; border-radius:8px; border:1px solid rgba(255,255,255,.15); background:rgba(255,255,255,.05); color:#fff; font-weight:700;" onchange="if(this.value!=='custom'){document.getElementById('delMinInput').value=this.value;}">
                                <option value="30">৩০ মিনিট</option>
                                <option value="60">১ ঘন্টা (৬০ মিনিট)</option>
                                <option value="120">২ ঘন্টা</option>
                                <option value="360">৬ ঘন্টা</option>
                                <option value="1440">২৪ ঘন্টা</option>
                                <option value="custom">✍️ নিজের মতো</option>
                            </select>
                            <input type="number" id="delMinInput" min="1" max="4320" value="60" style="width:90px; padding:8px 10px; border-radius:8px; border:1px solid rgba(255,255,255,.15); background:rgba(255,255,255,.05); color:#fff; font-weight:700; text-align:center;"> <span style="font-weight:700;">মিনিট</span>
                        </div>
                        <div class="sub" style="margin-top:8px;">ইউজার যে মুভি-ফাইল পায় সেটা বট থেকে কত মিনিট পরে অটো-ডিলিট হবে (৩০ মিনিট / ১ ঘন্টা / ২৪ ঘন্টা — যা খুশি)। ফাইলের ক্যাপশনেও এই সময়টাই লেখা যাবে। বট-কমান্ড /settime-এর সাথে সিঙ্ক করা।</div>
                    </div>
                    <div class="card">
                        <h3><i class="fa-solid fa-bullhorn" style="color:var(--warn)"></i> লগ/ব্রডকাস্ট মেসেজ অটো-ডিলিট</h3>
                        <div class="row" style="margin-top:6px; gap:10px;">
                            <select id="bcastHrSelect" style="padding:8px 10px; border-radius:8px; border:1px solid rgba(255,255,255,.15); background:rgba(255,255,255,.05); color:#fff; font-weight:700;" onchange="if(this.value!=='custom'){document.getElementById('bcastHrInput').value=this.value;}">
                                <option value="1">১ ঘণ্টা</option>
                                <option value="6">৬ ঘণ্টা</option>
                                <option value="24">২৪ ঘণ্টা</option>
                                <option value="72">৭২ ঘণ্টা</option>
                                <option value="0">অফ (কখনো ডিলিট হবে না)</option>
                                <option value="custom">✍️ নিজের মতো</option>
                            </select>
                            <input type="number" id="bcastHrInput" min="0" max="720" value="24" style="width:90px; padding:8px 10px; border-radius:8px; border:1px solid rgba(255,255,255,.15); background:rgba(255,255,255,.05); color:#fff; font-weight:700; text-align:center;"> <span style="font-weight:700;">ঘণ্টা</span>
                        </div>
                        <div class="sub" style="margin-top:8px;">ব্রডকাস্ট/লগ নোটিফিকেশন মেসেজগুলো ইউজারের চ্যাট থেকে কত ঘণ্টা পরে অটো-ডিলিট হবে (১ ঘণ্টা / ২৪ ঘণ্টা / ৭২ ঘণ্টা; ০ দিলে অফ)। বট-কমান্ড /setbcastdel-এর সাথে সিঙ্ক করা।</div>
                    </div>
                    <div class="card">
                        <h3><i class="fa-solid fa-image" style="color:var(--sky)"></i> Watch Now পোস্টার-কার্ড অটো-ডিলিট</h3>
                        <div class="row" style="margin-top:6px; gap:10px;">
                            <select id="startCardSelect" style="padding:8px 10px; border-radius:8px; border:1px solid rgba(255,255,255,.15); background:rgba(255,255,255,.05); color:#fff; font-weight:700;" onchange="if(this.value!=='custom'){document.getElementById('startCardInput').value=this.value;}">
                                <option value="5">৫ সেকেন্ড</option>
                                <option value="10">১০ সেকেন্ড</option>
                                <option value="30">৩০ সেকেন্ড</option>
                                <option value="60">১ মিনিট</option>
                                <option value="600">১০ মিনিট</option>
                                <option value="custom">✍️ নিজের মতো</option>
                            </select>
                            <input type="number" id="startCardInput" min="5" max="600" value="30" style="width:90px; padding:8px 10px; border-radius:8px; border:1px solid rgba(255,255,255,.15); background:rgba(255,255,255,.05); color:#fff; font-weight:700; text-align:center;"> <span style="font-weight:700;">সেকেন্ড</span>
                        </div>
                        <div class="sub" style="margin-top:8px;">লগ-চ্যানেলের Watch Now চাপলে ইউজার বটে START + পোস্টার-কার্ড পায় — সেই কার্ড (পুরনো ইউজারে /start-বাবলসহ) কত সেকেন্ড পরে অটো-ডিলিট হবে (৫ সেকেন্ড / ১০ সেকেন্ড / ৩০ সেকেন্ড / ১ মিনিট / ১০ মিনিট)।</div>
                    </div>
                    <div class="card">
                        <h3><i class="fa-solid fa-envelope-open-text" style="color:var(--acc2)"></i> রিকোয়েস্ট 'খুলে দেখুন' অটো-ডিলিট</h3>
                        <div class="row" style="margin-top:6px; gap:10px;">
                            <select id="reqDelSelect" style="padding:8px 10px; border-radius:8px; border:1px solid rgba(255,255,255,.15); background:rgba(255,255,255,.05); color:#fff; font-weight:700;" onchange="if(this.value!=='custom'){document.getElementById('reqDelInput').value=this.value;}">
                                <option value="5">৫ সেকেন্ড</option>
                                <option value="10">১০ সেকেন্ড</option>
                                <option value="15">১৫ সেকেন্ড</option>
                                <option value="30">৩০ সেকেন্ড</option>
                                <option value="60">১ মিনিট</option>
                                <option value="600">১০ মিনিট</option>
                                <option value="custom">✍️ নিজের মতো</option>
                            </select>
                            <input type="number" id="reqDelInput" min="5" max="600" value="15" style="width:90px; padding:8px 10px; border-radius:8px; border:1px solid rgba(255,255,255,.15); background:rgba(255,255,255,.05); color:#fff; font-weight:700; text-align:center;"> <span style="font-weight:700;">সেকেন্ড</span>
                        </div>
                        <div class="sub" style="margin-top:8px;">রিকোয়েস্ট-নোটিফিকেশনে ইউজার <b>👁️ খুলে দেখুন</b> চাপলেই মুভি-কার্ড দেখানো হয় — সেই মুহূর্ত থেকে এই সময় গুনে <b>নোটিফিকেশন + মুভি-কার্ড দুটোই</b> অটো-ডিলিট হয়ে চ্যাট একদম ক্লিন থাকবে (৫/১০/১৫/৩০ সেকেন্ড — যা খুশি সেট করুন, ডিফল্ট ১৫)। ইউজার খুলে না দেখলে কিছুই ডিলিট হবে না।</div>
                    </div>
                </div>
                <div class="row" style="margin-top:14px;">
                    <button class="btn btn-grad" onclick="saveTimers()"><i class="fa-solid fa-floppy-disk"></i> টাইমার সেটিংস সেভ করুন</button>
                    <span class="sub" style="font-size:12px; color:var(--mut);">সেভ হওয়ার সাথে সাথেই নতুন সব ডেলিভারি/পোস্ট নতুন সময়ে চলবে (আগে পাঠানো মেসেজের টাইমার বদলাবে না)।</span>
                </div>
            </section>

            <!-- ═══════════════ ⏰ SCHEDULE (মালিকের নতুন শিডিউল-সিস্টেম) ═══════════════ -->
            <section id="sec-schedule" class="sec">
                <h2 class="sec-title"><i class="fa-solid fa-clock"></i> শিডিউল করা পোস্ট</h2>
                <div class="note" style="margin-bottom:14px;">⏰ <b>যেভাবে চলে:</b> আপলোডের শেষ ধাপে বটে <b>"⏰ শিডিউল করুন"</b> বাটনে চেপে কাউন্টডাউন (১০/২০/৩০ মিনিট, ১ ঘণ্টা বা নিজের মতো) + 🚀 ব্রডকাস্ট+লগ / 📝 শুধু-লগ বেছে নিলে সময় হলে বট <b>নিজে থেকেই পাবলিশ</b> করে। <b>সিরিয়াল কিউ:</b> আগের মুভি পাবলিশ হওয়ার পরেই পরেরটার কাউন্টডাউন নতুন করে শুরু হয়। এখান থেকে চাইলে <b>টাইম বদল</b> (৩০→১৫ মিনিট) / <b>এখনই পাবলিশ</b> / <b>বাতিল</b> — সব করা যায়। বট রিস্টার্ট হলেও শিডিউল থেকে যায়।</div>
                <div class="tbl-wrap">
                    <table><thead><tr><th>মুভি</th><th>কোয়ালিটি</th><th>অ্যাকশন</th><th>কাউন্টডাউন</th><th>স্ট্যাটাস</th><th>অ্যাকশন কন্ট্রোল</th></tr></thead>
                    <tbody id="schedTableBody"><tr><td colspan="6" class="empty">লোড হচ্ছে...</td></tr></tbody></table>
                </div>
            </section>

            <!-- ═══════════════ 📊 LIVE STATS (নতুন — মালিকের ১১শ রাউন্ড) ═══════════════ -->
            <section id="sec-live" class="sec">
                <h2 class="sec-title"><i class="fa-solid fa-signal"></i> লাইভ স্ট্যাট — ডেইলি ও সাপ্তাহিক</h2>
                <div class="note" style="margin-bottom:14px;">🧹 <b>নিয়ম (মালিকের সিস্টেম):</b> ডেইলি বক্স প্রতি দিন নতুন করে শুরু হয়; সাপ্তাহিক বক্স আজসহ ৭ দিনের যোগফল — ৭ দিন পার হলে ডাটা অটো-ক্লিন হয়ে নতুন করে জমতে শুরু করে। অ্যাড-ফানেল/ভিউয়ার-স্ট্যাটও একই ৭-দিন রিটেনশনে ফ্রেশ হয়।</div>
                <h2 class="sec-title"><i class="fa-regular fa-calendar"></i> আজকের (ডেইলি)</h2>
                <div class="grid g5" style="margin-bottom:16px;">
                    <div class="card"><div class="stat-top"><h3>অ্যাক্টিভ ইউজার</h3><span class="ic green"><i class="fa-solid fa-user-check"></i></span></div><div class="big" id="lsDActive">0</div></div>
                    <div class="card"><div class="stat-top"><h3>ডাউনলোড</h3><span class="ic blue"><i class="fa-solid fa-download"></i></span></div><div class="big" id="lsDDownloads">0</div></div>
                    <div class="card"><div class="stat-top"><h3>অ্যাড-ভিউ</h3><span class="ic orange"><i class="fa-solid fa-tv"></i></span></div><div class="big" id="lsDAdViews">0</div></div>
                    <div class="card"><div class="stat-top"><h3>বিজ্ঞাপন-কয়েন নিল</h3><span class="ic red"><i class="fa-solid fa-coins"></i></span></div><div class="big" id="lsDAdcoin">0</div></div>
                    <div class="card"><div class="stat-top"><h3>কয়েনে আনলক</h3><span class="ic blue"><i class="fa-solid fa-lock-open"></i></span></div><div class="big" id="lsDCoinUnlock">0</div></div>
                    <div class="card"><div class="stat-top"><h3>VIP নিল</h3><span class="ic green"><i class="fa-solid fa-crown"></i></span></div><div class="big" id="lsDVip">0</div></div>
                    <div class="card"><div class="stat-top"><h3>শেয়ার-আনলক</h3><span class="ic orange"><i class="fa-solid fa-user-plus"></i></span></div><div class="big" id="lsDShare">0</div></div>
                    <div class="card"><div class="stat-top"><h3>নতুন রিকোয়েস্ট</h3><span class="ic red"><i class="fa-solid fa-envelope"></i></span></div><div class="big" id="lsDReqs">0</div></div>
                </div>
                <h2 class="sec-title"><i class="fa-solid fa-calendar-week"></i> সাপ্তাহিক — আজসহ ৭ দিন (৭ দিন পর অটো-ফ্রেশ)</h2>
                <div class="grid g5">
                    <div class="card"><div class="stat-top"><h3>অ্যাক্টিভ ইউজার</h3><span class="ic green"><i class="fa-solid fa-user-check"></i></span></div><div class="big" id="lsWActive">0</div></div>
                    <div class="card"><div class="stat-top"><h3>ডাউনলোড</h3><span class="ic blue"><i class="fa-solid fa-download"></i></span></div><div class="big" id="lsWDownloads">0</div></div>
                    <div class="card"><div class="stat-top"><h3>অ্যাড-ভিউ</h3><span class="ic orange"><i class="fa-solid fa-tv"></i></span></div><div class="big" id="lsWAdViews">0</div></div>
                    <div class="card"><div class="stat-top"><h3>বিজ্ঞাপন-কয়েন নিল</h3><span class="ic red"><i class="fa-solid fa-coins"></i></span></div><div class="big" id="lsWAdcoin">0</div></div>
                    <div class="card"><div class="stat-top"><h3>কয়েনে আনলক</h3><span class="ic blue"><i class="fa-solid fa-lock-open"></i></span></div><div class="big" id="lsWCoinUnlock">0</div></div>
                    <div class="card"><div class="stat-top"><h3>VIP নিল</h3><span class="ic green"><i class="fa-solid fa-crown"></i></span></div><div class="big" id="lsWVip">0</div></div>
                    <div class="card"><div class="stat-top"><h3>শেয়ার-আনলক</h3><span class="ic orange"><i class="fa-solid fa-user-plus"></i></span></div><div class="big" id="lsWShare">0</div></div>
                    <div class="card"><div class="stat-top"><h3>নতুন রিকোয়েস্ট</h3><span class="ic red"><i class="fa-solid fa-envelope"></i></span></div><div class="big" id="lsWReqs">0</div></div>
                </div>
            </section>

            <!-- ═══════════════ 🎬 MOVIES ═══════════════ -->
            <section id="sec-movies" class="sec">
                <h2 class="sec-title"><i class="fa-solid fa-film"></i> আপলোড করা মুভি</h2>
                <div class="tbl-wrap">
                    <div style="padding:14px 15px; border-bottom:1px solid var(--line); display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;">
                        <b style="color:#fff;"><i class="fa-solid fa-film" style="color:var(--acc)"></i> সব মুভি (<span id="movieTotal">0</span>)</b>
                        <input type="text" id="movieSearchInput" placeholder="🔍 মুভি সার্চ..." style="min-width:170px;">
                    </div>
                    <table><thead><tr><th>টাইটেল</th><th>কোয়ালিটি</th><th>ক্যাটাগরি</th><th>ভিউ</th><th>ডাউনলোড</th><th>অ্যাকশন</th></tr></thead>
                    <tbody id="movieTableBody"><tr><td colspan="6" class="empty">লোড হচ্ছে...</td></tr></tbody></table>
                </div>
            </section>

            <!-- ═══════════════ 📩 REQUESTS (নতুন) ═══════════════ -->
            <section id="sec-requests" class="sec">
                <h2 class="sec-title"><i class="fa-solid fa-envelope-open-text"></i> মুভি রিকোয়েস্ট</h2>
                <div style="padding:12px 15px; display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;">
                    <span style="font-size:12.5px; color:var(--mut);">ইউজাররা মিনি-অ্যাপের <b style="color:var(--acc)">📩 Request</b> বাটন থেকে যা চেয়েছে সব এখানে জমা হয় — নতুন রিকোয়েস্টে বটে মেসেজও যাবে।</span>
                    <div class="row">
                        <!-- 🗑 মালিকের নতুন নির্দেশ: রিফ্রেশের আগে "সব ডিলিট" — এক ক্লিকে সব রিকোয়েস্ট মুছে যাবে -->
                        <button class="btn btn-del" onclick="reqDeleteAll()"><i class="fa-solid fa-trash-can"></i> সব ডিলিট</button>
                        <button class="btn btn-grad" onclick="loadRequests()"><i class="fa-solid fa-rotate"></i> রিফ্রেশ</button>
                    </div>
                </div>
                <div class="tbl-wrap"><table><thead><tr><th>মুভি</th><th>রিকোয়েস্টার</th><th>সময়</th><th>স্ট্যাটাস</th><th>অ্যাকশন</th></tr></thead>
                <tbody id="reqTableBody"><tr><td colspan="5" class="empty">লোড হচ্ছে...</td></tr></tbody></table></div>
            </section>

            <!-- ═══════════════ 📢 BROADCAST MANAGER (মালিকের নতুন নির্দেশ — আলাদা লেআউট) ═══════════════
                 বট থেকে যা ব্রডকাস্ট করা হয় (মুভি-পোস্ট বা /cast ম্যানুয়াল মেসেজ) সব এখানে জমা হয়:
                 • ✏️ এডিট → রেকর্ড + সব ইউজারের চ্যাটের মেসেজও নতুন টেক্সটে বদলে যাবে
                 • 🗑 ডিলিট → সব ইউজারের চ্যাট থেকে মেসেজ মুছে যাবে + রেকর্ড মুছবে
                 • 🗑 সব ডিলিট → এক ক্লিকে সব ব্রডকাস্ট সব ইউজারের চ্যাট থেকে মুছে যাবে
                 • যে ইউজারের কাছে ব্রডকাস্ট যায়নি তার কপি লিস্টে নেই → প্যানেলেও আসবে না;
                   bcast_del ঘণ্টা (ডিফল্ট ২৪) পর রেকর্ডও এই লিস্ট থেকে অটো-মুছে যায় -->
            <section id="sec-broadcast" class="sec">
                <h2 class="sec-title"><i class="fa-solid fa-bullhorn"></i> ব্রডকাস্ট ম্যানেজার</h2>
                <div style="padding:12px 15px; display:flex; justify-content:space-between; align-items:center; gap:10px; flex-wrap:wrap;">
                    <span style="font-size:12.5px; color:var(--mut);">বট থেকে যা ব্রডকাস্ট করা হয়েছে (মুভি-পোস্ট বা ম্যানুয়াল মেসেজ) সব এখানে — <b style="color:var(--acc)">এডিট</b> করলে সব ইউজারের চ্যাটে টেক্সট বদলে যাবে, <b style="color:var(--bad)">ডিলিট</b> করলে সব ইউজারের চ্যাট থেকেই মুছে যাবে।</span>
                    <div class="row">
                        <button class="btn btn-ghost" onclick="loadBroadcasts()"><i class="fa-solid fa-rotate"></i> রিফ্রেশ</button>
                        <button class="btn btn-del" onclick="bcastDeleteAll()"><i class="fa-solid fa-trash-can"></i> সব ডিলিট</button>
                    </div>
                </div>
                <div class="note" style="margin-bottom:12px;">🧹 <b>অটো-ক্লিন (মালিকের নির্দেশ):</b> ব্রডকাস্ট-মেসেজ ইউজারের চ্যাট থেকে "লগ/ব্রডকাস্ট মেসেজ অটো-ডিলিট" সেটিংয়ের সময়ের পর (ডিফল্ট <b>২৪ ঘণ্টা</b>) নিজে নিজে মুছে যায় — তখন এই লিস্ট থেকেও রেকর্ডটা চলে যায়। যে ইউজারের কাছে ব্রডকাস্ট পৌঁছায়নি (ব্লক/বন্ধ) তার কপি লিস্টে থাকে না, তাই ওই রেকর্ড প্যানেলে আসবেই না। চাইলে এখনই ম্যানুয়ালি এডিট/ডিলিট করতে পারেন — ডিলিট করলে সব ইউজারের চ্যাট থেকেও মুছে যাবে।</div>
                <div class="tbl-wrap"><table><thead><tr><th>সময়</th><th>ধরন</th><th>কনটেন্ট</th><th>পৌঁছেছে / ব্যর্থ</th><th>অ্যাকশন</th></tr></thead>
                <tbody id="bcastTableBody"><tr><td colspan="5" class="empty">লোড হচ্ছে...</td></tr></tbody></table></div>
            </section>
        </main>

        <!-- Edit Modal -->
        <div id="editModal" style="display:none; position:fixed; inset:0; background:rgba(0,0,0,.7); z-index:2000; align-items:center; justify-content:center;">
            <div style="background:var(--card); padding:24px; border-radius:16px; width:92%; max-width:420px; border:1px solid var(--line);">
                <h3 style="color:var(--acc); margin-bottom:16px;"><i class="fa-solid fa-pen"></i> মুভি এডিট</h3>
                <input type="hidden" id="editId">
                <div style="margin-bottom:12px;"><label style="display:block; font-size:12px; color:var(--mut); margin-bottom:5px;">টাইটেল</label><input type="text" id="editTitle" style="width:100%;"></div>
                <div style="margin-bottom:12px;"><label style="display:block; font-size:12px; color:var(--mut); margin-bottom:5px;">পোস্টার File ID</label><input type="text" id="editPhoto" style="width:100%;" placeholder="নতুন Telegram File ID"></div>
                <div style="margin-bottom:12px;"><label style="display:block; font-size:12px; color:var(--mut); margin-bottom:5px;">কোয়ালিটি</label><input type="text" id="editQuality" style="width:100%;"></div>
                <div style="margin-bottom:12px;"><label style="display:block; font-size:12px; color:var(--mut); margin-bottom:5px;">🏷️ Series Tag — NEW / END (পুরো সিরিজে প্রযোজ্য, Save চাপলেই সবার কাছে চলে যাবে)</label>
                    <div class="tag-selector" id="tagSelector">
                        <button type="button" class="tag-opt selected-off" data-tag="" onclick="pickTag('', this)">ট্যাগ নেই</button>
                        <button type="button" class="tag-opt" data-tag="NEW" onclick="pickTag('NEW', this)">NEW</button>
                        <button type="button" class="tag-opt" data-tag="END" onclick="pickTag('END', this)">END</button>
                    </div>
                </div>
                <!-- 🔓 মালিকের ১০ম রাউন্ড: এই মুভি/সিরিজে "সব কোয়ালিটি আনলক"-এ কতটা অ্যাড দেখতে হবে —
                     মালিকের হাতে ম্যানুয়াল কন্ট্রোল (যেমন ৫ এপিসোডে ৩ অ্যাড দিলে ৩ অ্যাড দেখলেই ৫টাই আনলক);
                     খালি/0 = ডিফল্ট ৪। একই টাইটেলের সব ডকে (পুরো সিরিজে) প্রযোজ্য -->
                <div style="margin-bottom:12px;"><label style="display:block; font-size:12px; color:var(--mut); margin-bottom:5px;">🔓 আনলকে কতটা অ্যাড লাগবে? (খালি/0 = ডিফল্ট ৪ — পুরো সিরিজে প্রযোজ্য)</label><input type="number" id="editAds" min="0" max="50" style="width:100%;" placeholder="যেমন: 3 — ৩টা অ্যাড দেখলেই সব এপিসোড/কোয়ালিটি আনলক"></div>
                <!-- 🆕 মালিকের ১১শ রাউন্ড (স্ক্রিনশট-২): অ্যাডস-আনলক সুইচ — ১-২ কোয়ালিটিতে অ্যাডস-অপশন বন্ধ থাকে,
                     ৩+ তে অটোমেটিক চালু; এই সুইচে মালিক ম্যানুয়ালি জোর করে চালু/বন্ধ করতে পারবেন। ডিফল্ট: অটো। -->
                <div style="margin-bottom:12px;"><label style="display:block; font-size:12px; color:var(--mut); margin-bottom:5px;">📺 'বিজ্ঞাপন দেখে আনলক' অপশন (১-২ কোয়ালিটিতে ডিফল্ট অফ, ৩+ এ অটো-অন — এখানে ম্যানুয়ালি বদলাতে পারবেন)</label>
                    <select id="editAdsUnlock" style="width:100%; padding:9px; border-radius:10px; background:#0f172a; color:#e2e8f0; border:1px solid #334155;">
                        <option value="">⚙️ অটো (৩+ কোয়ালিটিতে চালু)</option>
                        <option value="true">✅ সবসময় চালু (ম্যানুয়াল)</option>
                        <option value="false">⛔ সবসময় বন্ধ (ম্যানুয়াল)</option>
                    </select></div>
                <!-- 🗑️ সাল ইনপুট সরানো হয়েছে (মালিকের নির্দেশ — সাল টাইটেলেই থাকে) -->
                <div style="margin-bottom:16px;"><label style="display:block; font-size:12px; color:var(--mut); margin-bottom:5px;">ক্যাটাগরি (কমা দিয়ে)</label><input type="text" id="editCategories" style="width:100%;" placeholder="Action, Thriller"></div>
                <div class="row">
                    <button class="btn btn-grad" style="flex:1;" onclick="saveMovieEdit()"><i class="fa-solid fa-floppy-disk"></i> সেভ</button>
                    <button class="btn btn-ghost" style="flex:1;" onclick="document.getElementById('editModal').style.display='none'">বাতিল</button>
                </div>
            </div>
        </div>
        <div class="toast" id="toast"></div>

        <script>
            function showToast(msg, ok) { const t = document.getElementById('toast'); t.innerText = msg; t.className = 'toast show ' + (ok ? 'ok' : 'err'); setTimeout(() => t.classList.remove('show'), 2600); }
            function showTab(name, btn) {
                document.querySelectorAll('.sec').forEach(s => s.classList.remove('active'));
                document.querySelectorAll('.tab-btn').forEach(b => b.classList.remove('active'));
                document.getElementById('sec-' + name).classList.add('active');
                btn.classList.add('active');
                if (name === 'overview') { fetchStats(); fetchFunnel(); }
                if (name === 'ads') fetchConfig();
                if (name === 'gate') { fetchConfig(); loadSeriesPerPage(); }  // 🎬 সিরিজ পেজিনেশন সেটিং-ও লোড
                if (name === 'gate') { loadAdminContact(); loadDisplaySettings(); }  // 🎧 অ্যাডমিন কন্টাক্ট + 🧭 ডিসপ্লে সেটিংস-ও লোড
                if (name === 'broadcast') loadBroadcasts();  // 📢 ব্রডকাস্ট ট্যাব খুললেই লোড (মালিকের নতুন নির্দেশ)
                if (name === 'requests') loadRequests();  // 📩 রিকোয়েস্ট ট্যাব খুললেই লোড (নতুন)
                if (name === 'schedule') loadSchedule();  // ⏰ শিডিউল ট্যাব খুললেই লোড (মালিকের নতুন শিডিউল-সিস্টেম)
                if (name === 'live') loadLiveStats();  // 📊 ১১শ রাউন্ড: লাইভ-স্ট্যাট ট্যাব
                if (name === 'manage') { fetchFunnel(); loadActivity(); }  // 🛠 ম্যানেজমেন্ট: ভিউয়ার + অ্যাক্টিভিটি-রেকর্ড
            }

            /* ═══ 🛠 ম্যানেজমেন্ট — ইউজার-অ্যাক্টিভিটি রেকর্ড (মালিকের নতুন নির্দেশ) ═══
               ১ দিন / ৭ দিন উইন্ডো; রেফার, কয়েন-খরচ, VIP, অ্যাড-কয়েন, ডেইলি-বোনাস, অ্যাড-আনলক —
               সব রেকর্ডে ফুল-নেম + @username + কপি-বাটন (টপ-ভিউয়ারের স্টাইলেই) */
            let _actCur = '7'; let _actData = null;
            function actSwitch(which) {
                _actCur = which;
                const t1 = document.getElementById('mATab1'), t7 = document.getElementById('mATab7');
                if (t1 && t7) {
                    t7.style.background = _actCur === '7' ? 'linear-gradient(135deg,#6366F1,#8B5CF6)' : '';
                    t7.style.color = _actCur === '7' ? '#fff' : '';
                    t1.style.background = _actCur === '1' ? 'linear-gradient(135deg,#6366F1,#8B5CF6)' : '';
                    t1.style.color = _actCur === '1' ? '#fff' : '';
                }
                if (_actData) _renderActivity(_actData); else loadActivity();
            }
            function _actUserCell(e) {
                const nm = (e.name || '').trim() || 'Unknown';
                const un = (e.username || '').trim();
                const unHtml = un
                    ? '<span style="color:#7DD3FC; font-weight:800;">@' + _escAdmin(un) + '</span> <button class="btn btn-ghost btn-mini" onclick="copyViewerUser(\'' + _escAdmin(un) + '\')" title="ইউজারনেম কপি করুন" style="padding:2px 8px;"><i class="fa-regular fa-copy"></i></button>'
                    : '<span style="color:var(--mut);">Unknown</span>';
                return '<b style="color:#fff;">' + _escAdmin(nm) + '</b>' +
                    '<div style="font-size:11px; margin-top:2px;">' + unHtml + '</div>' +
                    '<div style="font-size:10.5px; color:#64748b; margin-top:2px; display:flex; align-items:center; gap:6px;">ID: ' + e.uid +
                    ' <button class="btn btn-ghost btn-mini" onclick="copyViewerId(' + e.uid + ')" title="ID কপি করুন" style="padding:2px 8px;"><i class="fa-regular fa-copy"></i></button></div>';
            }
            function _actAgo(at) {
                if (!at) return '';
                const d = new Date(at); if (isNaN(d.getTime())) return '';
                const s = Math.max(0, Math.floor((Date.now() - d.getTime()) / 1000));
                if (s < 60) return 'এইমাত্র';
                if (s < 3600) return Math.floor(s / 60) + ' মিনিট আগে';
                if (s < 86400) return Math.floor(s / 3600) + ' ঘণ্টা আগে';
                return Math.floor(s / 86400) + ' দিন আগে';
            }
            function _actRows(arr, cellFn, cols) {
                if (!arr || !arr.length) return '<tr><td colspan="' + cols + '" class="empty">এই উইন্ডোতে কোনো রেকর্ড নেই</td></tr>';
                return arr.map(function(e, i) {
                    return '<tr><td>' + (i + 1) + '</td><td>' + _actUserCell(e) + '</td>' + cellFn(e) + '<td style="white-space:nowrap; color:var(--mut); font-size:11.5px;">' + _actAgo(e.at) + '</td></tr>';
                }).join('');
            }
            function _renderActivity(d) {
                const g = d.groups || {};
                const r1 = document.getElementById('actReferBody'), r2 = document.getElementById('actCoinBody'),
                      r3 = document.getElementById('actVipBody'), r4 = document.getElementById('actAdcoinBody'),
                      r5 = document.getElementById('actBonusBody'), r6 = document.getElementById('actAdUnlockBody');
                if (r1) r1.innerHTML = _actRows(g.refer, function(e) { return '<td style="font-size:12px;">' + _escAdmin(e.detail || '') + '</td><td><b style="color:var(--ok)">+' + (e.coins || 0) + '</b></td>'; }, 4);
                if (r2) r2.innerHTML = _actRows(g.coin, function(e) { return '<td style="font-size:12px;">' + _escAdmin(e.detail || '') + '</td><td><b style="color:#F87171">-' + (e.coins || 0) + ' 🪙</b></td>'; }, 4);
                if (r3) r3.innerHTML = _actRows(g.vip, function(e) { return '<td style="font-size:12px;">' + _escAdmin(e.detail || '') + '</td><td><b style="color:#F59E0B">-' + (e.coins || 0) + ' 🪙</b></td>'; }, 4);
                if (r4) r4.innerHTML = _actRows(g.adcoin, function(e) { return '<td><b style="color:var(--ok)">+' + (e.coins || 0) + '</b></td>'; }, 3);
                if (r5) r5.innerHTML = _actRows(g.bonus, function(e) { return '<td><b style="color:var(--ok)">+' + (e.coins || 0) + '</b></td>'; }, 3);
                if (r6) r6.innerHTML = _actRows(g.adunlock, function(e) { return '<td style="font-size:12px;">' + _escAdmin(e.detail || '') + '</td>'; }, 3);
            }
            async function loadActivity() {
                try {
                    const res = await fetch('/api/admin/activity?w=' + _actCur);
                    const d = await res.json();
                    if (!d.ok) { showToast('❌ অ্যাক্টিভিটি লোড ব্যর্থ', false); return; }
                    _actData = d;
                    _renderActivity(d);
                } catch(e) { showToast('❌ অ্যাক্টিভিটি লোড ব্যর্থ', false); }
            }

            /* ═══ 📊 STATS + FUNNEL ═══ */
            async function fetchStats() { try { const res = await fetch('/api/admin/stats'); const d = await res.json();
                document.getElementById('totalUsers').innerText = d.total_users; document.getElementById('todayUsers').innerText = d.today_users;
                document.getElementById('totalClicks').innerText = d.total_views || 0; document.getElementById('todayClicks').innerText = d.today_views || 0; document.getElementById('totalDownloads').innerText = d.total_clicks || 0;
                document.getElementById('activeUsers').innerText = d.active_users; } catch(e) {} }
            async function fetchFunnel() { try {
                const res = await fetch('/api/admin/funnel'); const d = await res.json(); if (!d.ok) return;
                const f = d.d7 || d.h24;
                document.getElementById('fStarts').innerText = f.starts; document.getElementById('fVerified').innerText = f.verified;
                document.getElementById('fDelivered').innerText = f.delivered;
                document.getElementById('fVerifiedBar').style.width = (f.starts ? Math.min(100, f.verified * 100 / f.starts) : 0) + '%';
                document.getElementById('fDeliveredBar').style.width = (f.starts ? Math.min(100, f.delivered * 100 / f.starts) : 0) + '%';
                document.getElementById('fComplete').innerText = 'কমপ্লিট: ' + f.complete_pct + '%';
                document.getElementById('fSuspect').innerText = 'সন্দেহজনক (বিকন ছাড়া): ' + f.suspect;
                document.getElementById('fUnique').innerText = 'ইউনিক ইউজার (৭ দিন): ' + ((d.unique_users_7d != null ? d.unique_users_7d : d.unique_users_24h) || 0);
                // 🆕 ১১শ রাউন্ড + ১৪শ রাউন্ড (স্ক্রিনশট-৯): টপ-ভিউয়ার — ১ দিন + ৭ দিন দুই-ভিউ;
                // ফুল-নেম; @username থাকলে দেখাবে + কপি-যোগ্য, না থাকলে **Unknown** (অ্যানোনিমাস বাদ)
                let _viewData = { '7': d.viewers || [], '1': d.viewers_1d || [] };
                _viewCur = _viewCur || '7';
                _renderViewers();
                function _renderViewers() {
                    const vt = document.getElementById('viewerTableBody');
                    if (!vt) return;
                    const t1 = document.getElementById('vTab1'), t7 = document.getElementById('vTab7');
                    if (t1 && t7) {
                        t7.style.background = _viewCur === '7' ? 'linear-gradient(135deg,#6366F1,#8B5CF6)' : '';
                        t7.style.color = _viewCur === '7' ? '#fff' : '';
                        t1.style.background = _viewCur === '1' ? 'linear-gradient(135deg,#6366F1,#8B5CF6)' : '';
                        t1.style.color = _viewCur === '1' ? '#fff' : '';
                    }
                    const arr = _viewData[_viewCur] || [];
                    if (!arr.length) { vt.innerHTML = '<tr><td colspan="5" class="empty">' + (_viewCur === '7' ? 'শেষ ৭ দিনে' : 'শেষ ২৪ ঘণ্টায়') + ' কেউ অ্যাড-গেট খোলেনি</td></tr>'; return; }
                    vt.innerHTML = arr.map(function(vv, i) {
                        const rate = vv.views ? Math.round(vv.verified * 100 / vv.views) : 0;
                        /* 🆕 ১৪শ রাউন্ড: ফুল-নেম + @username (না থাকলে Unknown) + ইউজারনেম-কপি + ID-কপি */
                        const nm = (vv.name || '').trim() || 'Unknown';
                        const un = (vv.username || '').trim();
                        const unHtml = un
                            ? '<span style="color:#7DD3FC; font-weight:800;">@' + _escAdmin(un) + '</span> <button class="btn btn-ghost btn-mini" onclick="copyViewerUser(\'' + _escAdmin(un) + '\')" title="ইউজারনেম কপি করুন" style="padding:2px 8px;"><i class="fa-regular fa-copy"></i></button>'
                            : '<span style="color:var(--mut);">Unknown</span>';
                        return '<tr><td>' + (i + 1) + '</td>' +
                            '<td><b style="color:#fff;">' + _escAdmin(nm) + '</b>' +
                            '<div style="font-size:11px; margin-top:2px;">' + unHtml + '</div>' +
                            '<div style="font-size:10.5px; color:#64748b; margin-top:2px; display:flex; align-items:center; gap:6px;">ID: ' + vv.uid +
                            ' <button class="btn btn-ghost btn-mini" onclick="copyViewerId(' + vv.uid + ')" title="ID কপি করুন" style="padding:2px 8px;"><i class="fa-regular fa-copy"></i></button></div></td>' +
                            '<td><b>' + vv.views + '</b></td><td><b style="color:var(--ok)">' + vv.verified + '</b></td>' +
                            '<td><span class="badge ' + (rate >= 60 ? 'b-green' : (rate >= 30 ? 'b-blue' : 'b-red')) + '">' + rate + '%</span></td></tr>';
                    }).join('');
                }
                if (typeof window.viewerSwitch !== 'function') {
                    window.viewerSwitch = function(which) { _viewCur = which; _renderViewers(); };
                }
                const tb = document.getElementById('linkTable');
                if (!d.links || !d.links.length) { tb.innerHTML = '<tr><td colspan="5" class="empty">এখনো কোনো গেট খোলা হয়নি (শেষ ৭ দিনে)</td></tr>'; return; }
                tb.innerHTML = d.links.map(l => {
                    const rate = l.starts ? Math.round(l.verified * 100 / l.starts) : 0;
                    const host = (() => { try { return new URL(l.link).hostname; } catch(e) { return l.link; } })();
                    // 🔖 লিংকের শেষ ৮ অক্ষর — একই ডোমেইনের একাধিক লিংক আলাদা করে চেনার জন্য
                    const tail = (l.link || '').slice(-8);
                    return '<tr><td class="link-cell" title="' + l.link + '"><a href="' + l.link + '" target="_blank" rel="noreferrer" style="color:var(--sky);text-decoration:none;">' + host + '</a><span class="tail-badge">#' + tail + '</span></td>' +
                        '<td>' + (l.adult ? '<span class="badge b-pink">অ্যাডাল্ট</span>' : '<span class="badge b-blue">নরমাল</span>') + '</td>' +
                        '<td><b>' + l.starts + '</b></td><td><b style="color:var(--ok)">' + l.verified + '</b></td>' +
                        '<td><span class="badge ' + (rate >= 60 ? 'b-green' : (rate >= 30 ? 'b-blue' : 'b-red')) + '">' + rate + '%</span></td></tr>';
                }).join('');
            } catch(e) {} }

            /* ═══ 📢 ADS CONFIG ═══ */
            let cfg = { links: [], adult_links: [] };
            async function fetchConfig() { try {
                const res = await fetch('/api/admin/config'); const d = await res.json(); if (!d.ok) return;
                cfg = d;
                document.getElementById('normalCount').innerText = d.links.length;
                document.getElementById('adultCount').innerText = d.adult_links.length;
                renderPool('normalPool', d.links, 'normal');
                renderPool('adultPool', d.adult_links, 'adult');
                document.getElementById('adWaitRange').value = d.ad_wait; document.getElementById('adWaitVal').innerText = d.ad_wait + 's';
                document.getElementById('watchWaitRange').value = (d.watch_wait || 5); document.getElementById('watchWaitVal').innerText = (d.watch_wait || 5) + 's';
                document.getElementById('adCountRange').value = d.ad_count; document.getElementById('adCountVal').innerText = d.ad_count + 'টি';
                // 🆕 ১১শ রাউন্ড: দুই গেটের সুইচ + কয়েন-সেটিং + মনিটেক-পুল
                document.getElementById('monetagToggle').checked = !!(d.monetag && d.monetag.enabled);
                document.getElementById('directGateToggle').checked = d.direct_ads_enabled !== false;
                document.getElementById('coinPerQualityInp').value = d.coin_per_quality || 10;
                document.getElementById('adcoinRewardInp').value = d.adcoin_reward || 5;
                document.getElementById('adcoinDailyInp').value = d.adcoin_daily || 3;
                document.getElementById('adcoinCooldownInp').value = d.adcoin_cooldown_h || 12;
                // 🆕 সিস্টেম-টাইমার (মালিকের নতুন নির্দেশ): ফাইল-ডিলিট / ব্রডকাস্ট-ডিলিট / কার্ড-ডিলিট / রিকোয়েস্ট-খুলে-দেখুন ডিলিট
                document.getElementById('delMinInput').value = d.del_minutes || 60;
                document.getElementById('bcastHrInput').value = (d.bcast_hours === 0 || d.bcast_hours) ? d.bcast_hours : 24;
                document.getElementById('startCardInput').value = d.start_card_sec || 30;
                document.getElementById('reqDelInput').value = d.req_del_sec || 15;
                fetchMonetag();
            } catch(e) {} }

            /* ═══ 🆕 সিস্টেম টাইমার (অ্যাডমিন প্যানেল কন্ট্রোল) ═══ */
            async function saveTimers() {
                const dm = parseInt(document.getElementById('delMinInput').value) || 60;
                const bh = parseInt(document.getElementById('bcastHrInput').value) || 0;
                const sc = parseInt(document.getElementById('startCardInput').value) || 30;
                const rd = parseInt(document.getElementById('reqDelInput').value) || 15;
                if (dm < 1) { showToast('⚠️ ফাইল-ডিলিট অন্তত ১ মিনিট দিন', false); return; }
                if (sc < 5) { showToast('⚠️ কার্ড-ডিলিট অন্তত ৫ সেকেন্ড দিন', false); return; }
                if (rd < 5) { showToast('⚠️ রিকোয়েস্ট খুলে-দেখুন ডিলিট অন্তত ৫ সেকেন্ড দিন', false); return; }
                try {
                    const res = await fetch('/api/admin/config', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ del_minutes: dm, bcast_hours: bh, start_card_sec: sc, req_del_sec: rd }) });
                    const d = await res.json();
                    if (d.ok) { showToast('✅ টাইমার সেটিংস সেভ হয়েছে! এখন থেকে নতুন সব ফাইল/পোস্ট নতুন সময়ে অটো-ডিলিট হবে', true); }
                    else showToast('❌ ' + (d.msg || 'সেভ করা যায়নি'), false);
                } catch(e) { showToast('❌ এরর', false); }
            }

            /* ═══ ⏰ শিডিউল (মালিকের নতুন শিডিউল-সিস্টেম) ═══ */
            let schedRows = []; let schedTickTimer = null;
            async function loadSchedule() { try {
                const res = await fetch('/api/admin/schedule'); const d = await res.json();
                schedRows = (d && d.items) ? d.items : [];
                renderSchedule();
                if (schedTickTimer) clearInterval(schedTickTimer);
                schedTickTimer = setInterval(renderSchedule, 30000);  // ⏳ লাইভ কাউন্টডাউন — প্রতি ৩০ সেকেন্ডে রিফ্রেশ
            } catch(e) { showToast('❌ শিডিউল লোড ব্যর্থ', false); } }
            function _fmtSchedRemain(sec) {
                if (sec === null || sec === undefined) return '—';
                if (sec === -1) return '⌛ কিউতে অপেক্ষমাণ (আগেরটা পাবলিশ হলে শুরু)';
                if (sec <= 0) return '⏰ এখনই পাবলিশ হচ্ছে...';
                const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60), s = sec % 60;
                return (h > 0 ? h + ' ঘণ্টা ' : '') + (m > 0 || h > 0 ? m + ' মিনিট ' : '') + s + ' সেকেন্ড বাকি';
            }
            function renderSchedule() {
                const tb = document.getElementById('schedTableBody'); if (!tb) return;
                if (!schedRows.length) { tb.innerHTML = '<tr><td colspan="6" class="empty">এখনো কোনো শিডিউল নেই — বটে আপলোডের শেষ ধাপে "⏰ শিডিউল করুন" চেপে শিডিউল করুন</td></tr>'; return; }
                tb.innerHTML = schedRows.map(function(s) {
                    const wait = s.status === 'waiting';
                    const act = s.action === 'bcast' ? '🚀 ব্রডকাস্ট + লগ' : '📝 শুধু লগ';
                    const st = wait ? '<span class="badge b-blue">⏳ অপেক্ষমাণ</span>' : '<span class="badge b-green">✅ পাবলিশড</span>';
                    const cd = wait ? '<b style="color:#C4B5FD;">' + _fmtSchedRemain(s.remaining_sec) + '</b> <small style="color:var(--mut)">(সেট: ' + s.minutes + ' মিনিট)</small>' : (s.published_at ? '<small style="color:var(--mut)">পাবলিশ: ' + new Date(s.published_at).toLocaleString() + '</small>' : '—');
                    const ctl = wait
                        ? '<button class="btn btn-ghost btn-mini" onclick="schedTime(\'' + s._id + '\')" style="margin-right:6px;"><i class="fa-solid fa-clock"></i> টাইম বদলান</button>' +
                          '<button class="btn btn-grad btn-mini" onclick="schedPublish(\'' + s._id + '\')" style="margin-right:6px;">▶ এখনই পাবলিশ</button>' +
                          '<button class="btn btn-del btn-mini" onclick="schedDelete(\'' + s._id + '\')">🗑 বাতিল</button>'
                        : '<small style="color:var(--mut)">—</small>';
                    return '<tr>' +
                        '<td><strong>' + (s.title || '') + '</strong></td>' +
                        '<td><small>' + (s.quals && s.quals.length ? s.quals.join(', ') : 'HD') + '</small></td>' +
                        '<td><small>' + act + '</small></td>' +
                        '<td>' + cd + '</td>' +
                        '<td>' + st + '</td>' +
                        '<td>' + ctl + '</td></tr>';
                }).join('');
            }
            // ⏱️ টাইম বদল (মালিকের নির্দেশ: "৩০ মিনিটের জায়গায় ১৫ মিনিট করে দিব") — কাউন্টডাউন নতুন করে শুরু হয়
            async function schedTime(id) { const r = schedRows.find(x => x._id === id); if (!r) return;
                const v = prompt('⏱️ "' + (r.title || '') + '" এর কাউন্টডাউন কত মিনিট করবেন?\n(বর্তমান সেট: ' + r.minutes + ' মিনিট — নতুন মিনিট লিখুন, যেমন 15)', r.minutes || 30);
                if (v === null) return; const m = parseInt(v); if (!m || m < 1 || m > 1440) { showToast('⚠️ ১–১৪৪০ মিনিটের মধ্যে দিন', false); return; }
                try { const res = await fetch('/api/admin/schedule/update', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id: id, minutes: m }) });
                    const d = await res.json(); if (d.ok) { showToast('✅ টাইম বদলানো হয়েছে — ' + m + ' মিনিট', true); loadSchedule(); } else showToast('❌ ' + (d.msg || 'বদলানো যায়নি'), false); } catch(e) { showToast('❌ এরর', false); } }
            // ▶ এখনই ম্যানুয়ালি পাবলিশ — পাবলিশ হলে পরের কিউ-আইটেমের কাউন্টডাউন নতুন করে শুরু হয়
            async function schedPublish(id) { if (!confirm('▶ এখনই পাবলিশ করবেন? (লগ + ব্রডকাস্ট যেভাবে সেট করা আছে)')) return;
                try { const res = await fetch('/api/admin/schedule/publish', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ id: id }) });
                    const d = await res.json(); if (d.ok) { showToast(d.log_ok ? '✅ পাবলিশ হয়ে গেছে! লগ পোস্টও হয়েছে' : '⚠️ পাবলিশ হয়েছে, কিন্তু লগ পোস্ট ব্যর্থ: ' + (d.log_err || ''), d.log_ok); loadSchedule(); } else showToast('❌ ' + (d.msg || 'পাবলিশ হয়নি'), false); } catch(e) { showToast('❌ এরর', false); } }
            // 🗑 শিডিউল বাতিল
            async function schedDelete(id) { if (!confirm('🗑 এই শিডিউলটা বাতিল করবেন?')) return;
                try { const res = await fetch('/api/admin/schedule/' + id, { method: 'DELETE' }); const d = await res.json();
                    if (d.ok) { schedRows = schedRows.filter(x => x._id !== id); renderSchedule(); showToast('🗑️ শিডিউল বাতিল হয়েছে', true); } else showToast('❌ ' + (d.msg || 'বাতিল হয়নি'), false); } catch(e) { showToast('❌ এরর', false); } }
            function renderPool(elId, links, pool) {
                const el = document.getElementById(elId);
                if (!links.length) { el.innerHTML = '<div class="empty">পুল খালি — উপরে লিংক যোগ করুন</div>'; return; }
                el.innerHTML = links.map(u => {
                    let host = u; try { host = new URL(u).hostname; } catch(e) {}
                    // 🔖 শেষ ৮ অক্ষরের ব্যাজ — পারফরম্যান্স টেবিলের #ব্যাজের সাথে মিলিয়ে চেনার জন্য
                    return '<div class="pool-item"><div><div class="url">' + u + '</div><div class="meta">' + host + ' <span class="tail-badge">#' + u.slice(-8) + '</span></div></div>' +
                        '<button class="btn btn-del btn-mini" onclick="delLink(\'' + pool + '\', this)" data-url="' + u.replace(/"/g, '&quot;') + '"><i class="fa-solid fa-trash"></i></button></div>';
                }).join('');
            }
            async function addLink(pool) {
                const input = document.getElementById(pool === 'normal' ? 'normalUrl' : 'adultUrl');
                const url = (input.value || '').trim();
                if (!url) { showToast('লিংক লিখুন', false); return; }
                try { const res = await fetch('/api/admin/links', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({pool: pool, action: 'add', url: url}) });
                    const d = await res.json(); if (d.ok) { input.value = ''; fetchConfig(); showToast('✅ লিংক যোগ হয়েছে', true); } else showToast('❌ ' + (d.msg || 'ব্যর্থ'), false);
                } catch(e) { showToast('❌ এরর', false); } }
            async function delLink(pool, btn) {
                const url = btn.getAttribute('data-url');
                if (!confirm('এই লিংক মুছে ফেলবেন?')) return;
                try { const res = await fetch('/api/admin/links', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({pool: pool, action: 'del', url: url}) });
                    const d = await res.json(); if (d.ok) { fetchConfig(); showToast('🗑️ মুছে ফেলা হয়েছে', true); } else showToast('❌ ব্যর্থ', false);
                } catch(e) { showToast('❌ এরর', false); } }

            /* ═══ 🛡️ GATE SETTINGS ═══ */
            async function saveGate() {
                const body = { ad_wait: parseInt(document.getElementById('adWaitRange').value),
                               watch_wait: parseInt(document.getElementById('watchWaitRange').value),
                               ad_count: parseInt(document.getElementById('adCountRange').value) };
                try { const res = await fetch('/api/admin/config', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body) });
                    const d = await res.json(); if (d.ok) showToast('✅ গেট সেটিংস সেভ হয়েছে — এখনই সব ইউজারের জন্য চালু', true); else showToast('❌ ব্যর্থ', false);
                } catch(e) { showToast('❌ এরর', false); } }

            /* ═══ 🆕 ১১শ রাউন্ড: মনিটেক-ম্যানেজার + ডাইরেক্ট-গেট সুইচ + কয়েন-সেটিং + লাইভ-স্ট্যাট ═══ */
            function _escAdmin(s) { return String(s == null ? '' : s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }
            async function fetchMonetag() { try {
                const res = await fetch('/api/admin/monetag'); const d = await res.json(); if (!d.ok) return;
                const el = document.getElementById('monetagPool');
                if (!(d.entries || []).length) { el.innerHTML = '<div class="empty">পুল খালি — উপরে কোড/লিঙ্ক যোগ করুন (রোটেশনে ঘুরবে)</div>'; return; }
                el.innerHTML = d.entries.map(function(e) {
                    const v = e.value || '';
                    const label = e.type === 'code' ? '📺 SDK কোড' : '🔗 ডাইরেক্ট লিঙ্ক';
                    return '<div class="pool-item"><div><div class="url">' + _escAdmin(v.slice(0, 90)) + '</div><div class="meta">' + label + '</div></div>' +
                        '<button class="btn btn-del btn-mini" onclick="delMonetagEntry(this)" data-v="' + _escAdmin(v) + '" data-t="' + e.type + '"><i class="fa-solid fa-trash"></i></button></div>';
                }).join('');
            } catch(e) {} }
            async function monetagPost(body, okMsg) { try {
                const res = await fetch('/api/admin/monetag', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body) });
                const d = await res.json(); if (d.ok) { fetchMonetag(); if (okMsg) showToast(okMsg, true); } else showToast('❌ ' + (d.msg || 'ব্যর্থ'), false);
            } catch(e) { showToast('❌ এরর', false); } }
            function saveMonetagToggle(on) { monetagPost({action: 'toggle', enabled: on}, on ? '📺 মনিটেক গেট চালু' : '🚫 মনিটেক গেট বন্ধ'); }
            async function addMonetagCode() { const i = document.getElementById('monetagCodeInp'); const v = (i.value || '').trim(); if (!v) { showToast('কোড লিখুন', false); return; } await monetagPost({action: 'add_code', value: v}, '✅ মনিটেক কোড যোগ হয়েছে'); i.value = ''; }
            async function addMonetagLink() { const i = document.getElementById('monetagLinkInp'); const v = (i.value || '').trim(); if (!v) { showToast('লিঙ্ক লিখুন', false); return; } await monetagPost({action: 'add_link', value: v}, '✅ মনিটেক ডাইরেক্ট লিঙ্ক যোগ হয়েছে'); i.value = ''; }
            async function delMonetagEntry(btn) { const v = btn.getAttribute('data-v'); if (!confirm('এই এন্ট্রি মুছে ফেলবেন?')) return; await monetagPost({action: 'del', value: v}, '🗑️ মুছে ফেলা হয়েছে'); }
            function saveDirectGateToggle(on) {
                fetch('/api/admin/config', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({direct_ads_enabled: on}) })
                    .then(r => r.json()).then(d => showToast(d.ok ? (on ? '🔗 ডাইরেক্ট-লিঙ্ক গেট চালু' : '🚫 ডাইরেক্ট-লিঙ্ক গেট বন্ধ') : '❌ ব্যর্থ', d.ok)); }
            async function saveCoinCfg() {
                const body = { coin_per_quality: parseInt(document.getElementById('coinPerQualityInp').value || '0', 10) || null,
                               adcoin_reward: parseInt(document.getElementById('adcoinRewardInp').value || '0', 10) || null,
                               adcoin_daily: parseInt(document.getElementById('adcoinDailyInp').value || '0', 10) || null,
                               adcoin_cooldown_h: parseInt(document.getElementById('adcoinCooldownInp').value || '0', 10) || null };
                try { const res = await fetch('/api/admin/config', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body) });
                    const d = await res.json(); if (d.ok) showToast('✅ কয়েন-সেটিং সেভ হয়েছে', true); else showToast('❌ ব্যর্থ', false);
                } catch(e) { showToast('❌ এরর', false); } }
            let _viewCur = '7';  // 🆕 ১৪শ রাউন্ড: টপ-ভিউয়ারের সক্রিয় ট্যাব (1 = ২৪ঘ, 7 = ৭দিন)
            function copyViewerId(id) { try { navigator.clipboard.writeText(String(id)); showToast('📋 ইউজার আইডি কপি হয়েছে: ' + id, true); } catch(e) {} }
            function copyViewerUser(un) { try { navigator.clipboard.writeText('@' + un); showToast('📋 ইউজারনেম কপি হয়েছে: @' + un, true); } catch(e) {} }
            async function loadLiveStats() { try {
                const res = await fetch('/api/admin/livestats'); const d = await res.json(); if (!d.ok) return;
                [['D', d.daily], ['W', d.weekly]].forEach(function(row) {
                    const pfx = row[0], s = row[1] || {};
                    document.getElementById('ls' + pfx + 'Active').innerText = s.active || 0;
                    document.getElementById('ls' + pfx + 'Downloads').innerText = s.downloads || 0;
                    document.getElementById('ls' + pfx + 'AdViews').innerText = s.ad_views || 0;
                    document.getElementById('ls' + pfx + 'Adcoin').innerText = s.adcoin || 0;
                    document.getElementById('ls' + pfx + 'CoinUnlock').innerText = (s.coin_unlock_file || 0) + (s.coin_unlock_all || 0) + (s.file_unlock_ad || 0);
                    document.getElementById('ls' + pfx + 'Vip').innerText = s.vip || 0;
                    document.getElementById('ls' + pfx + 'Share').innerText = s.share_unlock || 0;
                    document.getElementById('ls' + pfx + 'Reqs').innerText = s.requests || 0;
                });
            } catch(e) {} }

            /* ═══ 🎬 সিরিজ পেজিনেশন (নতুন ফিচার) ═══ */
            async function saveSeriesPerPage() {
                const v = parseInt(document.getElementById('seriesPerPageInput').value);
                if (!v || v < 1 || v > 50) { showToast('⚠️ ১–৫০ এর মধ্যে সংখ্যা দিন', false); return; }
                try { const res = await fetch('/api/admin/series-per-page', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({value: v}) });
                    const d = await res.json(); if (d.ok) showToast('✅ সেভ হয়েছে — এখন পপ-আপে প্রতি পেজে ' + d.value + 'টি এপিসোড', true); else showToast('❌ ব্যর্থ', false);
                } catch(e) { showToast('❌ এরর', false); } }
            /* ═══ 🧭 ডিসপ্লে সেটিংস (নতুন — মালিকের নির্দেশ) ═══
               ডাউনলোড লিস্টের ডিফল্ট ক্রম (Oldest/Newest first) + কম্বাইন্ড-ফাইলের অবস্থান (নিচে/উপরে)
               + নতুন EP দিলে ২৪ ঘণ্টার অটো-উল্টানো চালু/বন্ধ — সব অ্যাডমিন এখান থেকে কন্ট্রোল করবে */
            let __autoFlipOn = true;
            function paintAutoFlip() { const b = document.getElementById('autoFlipBtn'); if (b) { b.textContent = __autoFlipOn ? '⚡ চালু আছে' : '⛔ বন্ধ আছে'; b.className = 'btn ' + (__autoFlipOn ? 'btn-grad' : 'btn-ghost'); } }
            function toggleAutoFlip() { __autoFlipOn = !__autoFlipOn; paintAutoFlip(); }
            async function loadDisplaySettings() {
                try { const res = await fetch('/api/admin/display-settings'); const d = await res.json(); if (!d.ok) return;
                    document.getElementById('defOrderSelect').value = d.series_default_order;
                    document.getElementById('comboPosSelect').value = d.combo_position;
                    __autoFlipOn = d.auto_flip_on_new !== false; paintAutoFlip();
                } catch(e) {}
            }
            async function saveDisplaySettings() {
                try { const res = await fetch('/api/admin/display-settings', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({
                        series_default_order: document.getElementById('defOrderSelect').value,
                        combo_position: document.getElementById('comboPosSelect').value,
                        auto_flip_on_new: __autoFlipOn }) });
                    const d = await res.json(); if (d.ok) showToast('✅ ডিসপ্লে সেটিংস সেভ হয়েছে — অ্যাপে ৫ মিনিটের মধ্যে কাজ করবে', true); else showToast('❌ ব্যর্থ', false);
                } catch(e) { showToast('❌ এরর', false); }
            }
            /* 🎧 অ্যাডমিন কন্টাক্ট — অ্যাপের সাপোর্ট-মেনু (Request-এর পাশের 🎧 বাটন) যে অ্যাকাউন্টে মেসেজ খুলবে */
            async function saveAdminContact() {
                const v = document.getElementById('adminContactInput').value.trim().replace(/^@+/, '');
                if (!v) { showToast('⚠️ ইউজারনেম লিখুন', false); return; }
                try { const res = await fetch('/api/admin/contact', { method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({username: v}) });
                    const d = await res.json(); if (d.ok) showToast('✅ অ্যাডমিন কন্টাক্ট সেভ: @' + d.username, true); else showToast('❌ ব্যর্থ', false);
                } catch(e) { showToast('❌ এরর', false); } }
            async function loadAdminContact() {
                try { const res = await fetch('/api/contact'); const d = await res.json();
                    document.getElementById('adminContactInput').value = d.username ? '@' + d.username : '';
                } catch(e) {} }
            async function loadSeriesPerPage() {
                try { const res = await fetch('/api/settings/public'); const s = await res.json();
                    document.getElementById('seriesPerPageInput').value = Math.max(1, s.series_per_page || 10);
                } catch(e) {} }

            /* ═══ 🎬 MOVIES ═══ */
            let allMovies = [];
            async function fetchMovies() { try { const res = await fetch('/api/admin/movies'); allMovies = await res.json();
                document.getElementById('movieTotal').innerText = allMovies.length; renderMovies(allMovies); } catch(e) {} }
            function renderMovies(list) {
                const tbody = document.getElementById('movieTableBody');
                if (!list.length) { tbody.innerHTML = '<tr><td colspan="6" class="empty">কোনো মুভি নেই</td></tr>'; return; }
                tbody.innerHTML = list.map(m => '<tr id="row-' + m._id + '">' +
                    '<td><strong>' + (m.title || '') + '</strong>' + (m.tag === 'NEW' ? '<span class="table-tag new">NEW</span>' : (m.tag === 'END' ? '<span class="table-tag end">END</span>' : '')) + (pinnedTitles.indexOf(m.title || '') !== -1 ? ' <span class="badge b-blue">📌</span>' : '') + '<br><small style="color:var(--mut)">ID: ' + m._id + '</small></td>' +
                    '<td>' + (m.quality || 'N/A') + '</td><td>' + (m.categories || []).join(', ') + '</td>' +
                    '<td><span class="badge b-blue"><i class="fa-solid fa-eye"></i> ' + (m.views || 0) + '</span></td>' +
                    '<td><span class="badge b-green"><i class="fa-solid fa-download"></i> ' + (m.clicks || 0) + '</span></td>' +
                    '<td><button class="btn btn-ghost btn-mini" onclick="openEditModal(\'' + m._id + '\')" style="margin-right:6px;"><i class="fa-solid fa-pen"></i> এডিট</button>' +
                    '<button class="btn btn-ghost btn-mini" data-pin="' + encodeURIComponent(m.title || '') + '" onclick="togglePin(this)" style="margin-right:6px;">📌</button>' +
                    '<button class="btn btn-del btn-mini" onclick="deleteMovie(\'' + m._id + '\')"><i class="fa-solid fa-trash"></i></button></td></tr>').join('');
                markPinnedRows(); }
            /* ═══ 📌 পিন ম্যানেজার (নতুন): পিন করা মুভি মিনি-অ্যাপের "পিন করা মুভি" স্লাইডারে বসে — সর্বোচ্চ ৫টা ═══ */
            let pinnedTitles = [];
            async function loadPinned() { try { const res = await fetch('/api/admin/pinned'); pinnedTitles = (await res.json()).map(x => x.title || ''); } catch(e) { pinnedTitles = []; } }
            function markPinnedRows() { document.querySelectorAll('#movieTableBody [data-pin]').forEach(function(b) { const t = decodeURIComponent(b.dataset.pin || ''); const on = pinnedTitles.indexOf(t) !== -1; b.innerHTML = on ? '📍 আনপিন' : '📌 পিন'; b.style.color = on ? 'var(--acc)' : ''; }); }
            async function togglePin(btn) { const title = decodeURIComponent(btn.dataset.pin || ''); if (!title) return;
                try { const res = await fetch('/api/admin/pin', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({ title: title }) }); const d = await res.json();
                    if (d.ok) { if (d.pinned) { pinnedTitles.push(title); showToast('📌 পিন হয়েছে — অ্যাপের "পিন করা মুভি" স্লাইডারে বসবে', true); } else { pinnedTitles = pinnedTitles.filter(t => t !== title); showToast('📌 আনপিন হয়েছে', true); } markPinnedRows(); renderMovies(allMovies); }
                    else showToast('❌ ' + (d.detail || 'এরর'), false); } catch(e) { showToast('❌ এরর', false); } }
            document.getElementById('movieSearchInput').addEventListener('input', function(e) {
                const q = e.target.value.toLowerCase();
                renderMovies(allMovies.filter(m => (m.title||'').toLowerCase().includes(q) || (m.quality||'').toLowerCase().includes(q) || (m.categories||[]).join(' ').toLowerCase().includes(q))); });
            async function deleteMovie(id) { if (!confirm('এই ফাইল মুছবেন?')) return;
                try { const res = await fetch('/api/admin/movie/' + id, { method: 'DELETE' }); const d = await res.json();
                    if (d.ok) { const r = document.getElementById('row-' + id); if (r) r.remove(); allMovies = allMovies.filter(m => m._id !== id); document.getElementById('movieTotal').innerText = allMovies.length; fetchStats(); showToast('🗑️ মুছে ফেলা হয়েছে', true); } } catch(e) {} }
            // 🏷️ ট্যাগ সিলেক্টর (নতুন ফিচার): Edit মোডালে NEW/END বেছে Save চাপলে পুরো সিরিজে প্রয়োগ
            let currentEditTag = '';
            function pickTag(tag, btnEl) {
                currentEditTag = tag;
                document.querySelectorAll('#tagSelector .tag-opt').forEach(function(b) { b.classList.remove('selected-new', 'selected-end', 'selected-off'); });
                btnEl.classList.add(tag === 'NEW' ? 'selected-new' : (tag === 'END' ? 'selected-end' : 'selected-off'));
            }
            function applyTagSelection(tag) {
                document.querySelectorAll('#tagSelector .tag-opt').forEach(function(b) {
                    b.classList.remove('selected-new', 'selected-end', 'selected-off');
                    if ((b.dataset.tag || '') === tag) b.classList.add(tag === 'NEW' ? 'selected-new' : (tag === 'END' ? 'selected-end' : 'selected-off'));
                });
            }
            function openEditModal(id) { const m = allMovies.find(x => x._id === id); if (!m) return;
                document.getElementById('editId').value = m._id; document.getElementById('editTitle').value = m.title || '';
                document.getElementById('editPhoto').value = m.photo_id || ''; document.getElementById('editQuality').value = m.quality || '';
                document.getElementById('editCategories').value = (m.categories || []).join(', ');
                document.getElementById('editAds').value = (m.ads_required && parseInt(m.ads_required, 10)) ? parseInt(m.ads_required, 10) : '';
                /* 🆕 ১১শ রাউন্ড: অ্যাডস-আনলক সুইচ (অটো/চালু/বন্ধ) */
                document.getElementById('editAdsUnlock').value = (m.ads_unlock === true) ? 'true' : (m.ads_unlock === false) ? 'false' : '';
                currentEditTag = m.tag || ''; applyTagSelection(currentEditTag);
                document.getElementById('editModal').style.display = 'flex'; }
            async function saveMovieEdit() {
                const id = document.getElementById('editId').value;
                /* 🆕 ১১শ রাউন্ড: সুইচ থেকে ads_unlock — অটো = null (সার্ভার ফিল্ড মুছে অটো-নিয়ম চালু) */
                const _auVal = document.getElementById('editAdsUnlock').value;
                const _adsUnlock = _auVal === 'true' ? true : (_auVal === 'false' ? false : null);
                const data = { title: document.getElementById('editTitle').value, photo_id: document.getElementById('editPhoto').value,
                    quality: document.getElementById('editQuality').value,
                    categories: document.getElementById('editCategories').value.split(',').map(s => s.trim()).filter(Boolean),
                    tag: currentEditTag,
                    ads_required: parseInt(document.getElementById('editAds').value || '0', 10) || 0,
                    ads_unlock: _adsUnlock };
                try { const res = await fetch('/api/admin/movie/' + id, { method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data) });
                    const r = await res.json();
                    if (r.ok) { showToast('✅ মুভি আপডেট হয়েছে', true); document.getElementById('editModal').style.display = 'none'; fetchMovies(); }
                    else showToast('❌ ' + (r.detail || 'এরর'), false); } catch(e) { showToast('❌ এরর', false); } }

            /* ═══ 📩 মুভি রিকোয়েস্ট ম্যানেজার (নতুন) ═══ */
            let allRequests = [];
            async function loadRequests() { try { const res = await fetch('/api/admin/requests'); allRequests = await res.json(); renderRequests(); } catch(e) { showToast('❌ রিকোয়েস্ট লোড ব্যর্থ', false); } }
            function renderRequests() { const tb = document.getElementById('reqTableBody'); if (!allRequests.length) { tb.innerHTML = '<tr><td colspan="5" class="empty">এখনো কোনো রিকোয়েস্ট নেই</td></tr>'; return; }
                /* 🛠 গ্রুপিং (মালিকের রিকোয়েস্ট): সেম মুভি কেউ বারবার চাইলে প্যানেলেও একটাই রো —
                   সাথে "N বার" কাউন্ট-ব্যাজ (মিনি-অ্যাপের মতোই)। রো-তে সর্বশেষ এন্ট্রির নাম/স্ট্যাটাস/অ্যাকশন থাকে
                   (লিস্ট নতুন-আগে সর্ট করা, তাই প্রথমটাই সর্বশেষ); মুছতে চাইলে এডিট/ডিলিট করলে বাকিগুলো আলাদা করে দেখা যাবে */
                const groups = []; const gmap = {};
                allRequests.forEach(function(r) {
                    const key = String(r.title || '').trim().toUpperCase();
                    if (key && gmap[key]) { gmap[key].count++; return; }
                    const g = { main: r, count: 1 }; if (key) gmap[key] = g; groups.push(g);
                });
                tb.innerHTML = groups.map(g => { const r = g.main; return '<tr id="req-' + r._id + '">' +
                    '<td><strong>' + (r.title || '') + '</strong>' + (r.year ? ' <small style="color:var(--mut)">(' + r.year + ')</small>' : '') + (g.count > 1 ? ' <span class="req-count-badge">' + g.count + ' বার</span>' : '') + '</td>' +
                    '<td>' + (r.name || 'User') + ' ' + (r.username || '') + '<br><small style="color:var(--mut)">ID: ' + r.uid + '</small></td>' +
                    '<td><small style="color:var(--mut)">' + new Date(r.created_at).toLocaleDateString() + '</small></td>' +
                    '<td>' + (r.status === 'done' ? '<span class="badge b-green">✅ Done</span>' : '<span class="badge b-blue">⏳ Pending</span>') + '</td>' +
                    '<td><button class="btn btn-ghost btn-mini" onclick="reqToggle(\'' + r._id + '\')" style="margin-right:6px;">' + (r.status === 'done' ? '⏳ আবার খুলুন' : '✅ Done') + '</button>' +
                    '<button class="btn btn-grad btn-mini" onclick="reqReply(\'' + r._id + '\')" style="margin-right:6px;"><i class="fa-solid fa-comment"></i> রিপ্লাই</button>' +
                    '<button class="btn btn-ghost btn-mini" onclick="reqEdit(\'' + r._id + '\')" style="margin-right:6px;"><i class="fa-solid fa-pen"></i></button>' +
                    '<button class="btn btn-del btn-mini" onclick="reqDelete(\'' + r._id + '\')"><i class="fa-solid fa-trash"></i></button></td></tr>'; }).join(''); }
            async function reqReply(id) { const r = allRequests.find(x => x._id === id); if (!r) return; const msg = prompt('💬 ' + (r.name || 'User') + (r.username || '') + ' কে উত্তর পাঠান (তার বটে যাবে):\n— রিকোয়েস্ট: ' + (r.title || ''), ''); if (msg === null || !msg.trim()) return;
                try { const res = await fetch('/api/admin/request/reply', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({ id: id, text: msg.trim() }) }); const d = await res.json(); if (d.ok) { r.status = 'done'; renderRequests(); showToast('✅ ইউজারের বটে উত্তর গিয়েছে', true); } else showToast('❌ ' + (d.detail || 'এরর'), false); } catch(e) { showToast('❌ এরর', false); } }
            async function reqToggle(id) { const r = allRequests.find(x => x._id === id); if (!r) return; const ns = r.status === 'done' ? 'pending' : 'done';
                try { const res = await fetch('/api/admin/request/update', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({ id: id, status: ns }) }); const d = await res.json(); if (d.ok) { r.status = ns; renderRequests(); showToast('✅ আপডেট হয়েছে', true); } } catch(e) {} }
            async function reqEdit(id) { const r = allRequests.find(x => x._id === id); if (!r) return; const nt = prompt('✏️ রিকোয়েস্ট টাইটেল বদলান:', r.title || ''); if (nt === null || !nt.trim()) return;
                try { const res = await fetch('/api/admin/request/update', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({ id: id, title: nt.trim() }) }); const d = await res.json(); if (d.ok) { r.title = nt.trim(); renderRequests(); showToast('✅ টাইটেল বদলানো হয়েছে', true); } } catch(e) {} }
            async function reqDelete(id) { if (!confirm('এই রিকোয়েস্ট মুছবেন?')) return;
                try { const res = await fetch('/api/admin/request/' + id, { method: 'DELETE' }); const d = await res.json(); if (d.ok) { allRequests = allRequests.filter(x => x._id !== id); renderRequests(); showToast('🗑️ মুছে ফেলা হয়েছে', true); } } catch(e) {} }

            /* ═══ 📢 ব্রডকাস্ট ম্যানেজার (মালিকের নতুন নির্দেশ — আলাদা লেআউট) ═══ */
            let allBcasts = [];
            function _bcastTypeIcon(t) { return t === 'photo' ? '🖼️ ছবি' : (t === 'video' ? '🎥 ভিডিও' : (t === 'animation' ? '🎞 GIF' : (t === 'document' ? '📄 ফাইল' : (t === 'audio' ? '🎵 অডিও' : (t === 'video_note' ? '📹 ভিডিও-নোট' : (t === 'voice' ? '🎤 ভয়েস' : '💬 টেক্সট')))))); }
            async function loadBroadcasts() { try { const res = await fetch('/api/admin/broadcasts'); allBcasts = await res.json(); renderBroadcasts(); } catch(e) { showToast('❌ ব্রডকাস্ট লোড ব্যর্থ', false); } }
            function renderBroadcasts() { const tb = document.getElementById('bcastTableBody'); if (!tb) return;
                if (!allBcasts.length) { tb.innerHTML = '<tr><td colspan="5" class="empty">এখনো কোনো ব্রডকাস্ট রেকর্ড নেই — বটে /cast দিয়ে বা মুভি আপলোড করে ব্রডকাস্ট করলে এখানে জমা হবে</td></tr>'; return; }
                tb.innerHTML = allBcasts.map(function(b) {
                    const cap = (b.caption || '').replace(/<[^>]+>/g, ' ').replace(/\s+/g, ' ').trim();
                    const prev = cap.length > 90 ? cap.slice(0, 90) + '…' : (cap || '(শুধু মিডিয়া-মেসেজ)');
                    const ttl = b.btype === 'movie' ? '🎬 মুভি-পোস্ট' + (b.title ? '<br><small style="color:var(--mut)">' + b.title + '</small>' : '') : '📢 ম্যানুয়াল ব্রডকাস্ট';
                    return '<tr>' +
                        '<td><small style="color:var(--mut)">' + new Date(b.created_at).toLocaleString() + '</small></td>' +
                        '<td><small>' + ttl + '</small></td>' +
                        '<td style="max-width:320px;"><small>' + _bcastTypeIcon(b.content_type) + ' — ' + prev + '</small></td>' +
                        '<td><span class="badge b-green">✅ ' + (b.success || 0) + '</span> <span class="badge b-red">🚫 ' + (b.failed || 0) + '</span></td>' +
                        '<td><button class="btn btn-ghost btn-mini" onclick="bcastEdit(\'' + b._id + '\')" style="margin-right:6px;"><i class="fa-solid fa-pen"></i> এডিট</button>' +
                        '<button class="btn btn-del btn-mini" onclick="bcastDelete(\'' + b._id + '\')">🗑 ডিলিট</button></td></tr>'; }).join(''); }
            // ✏️ ব্রডকাস্ট এডিট — সব ইউজারের চ্যাটের মেসেজও নতুন টেক্সটে বদলে যাবে (ম্যানুয়ালি, মালিকের নির্দেশ)
            async function bcastEdit(id) { const b = allBcasts.find(x => x._id === id); if (!b) return;
                const nv = prompt('✏️ ব্রডকাস্ট টেক্সট এডিট করুন (সব ইউজারের চ্যাটের মেসেজও বদলে যাবে):', b.caption || ''); if (nv === null || !nv.trim()) return;
                try { const res = await fetch('/api/admin/broadcast/edit', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({ id: id, caption: nv.trim() }) });
                    const d = await res.json(); if (d.ok) { b.caption = nv.trim(); renderBroadcasts(); showToast('✅ এডিট হয়েছে — ' + (d.edited || 0) + ' জন ইউজারের মেসেজ আপডেট হয়েছে', true); } else showToast('❌ ' + (d.msg || 'এডিট হয়নি'), false); } catch(e) { showToast('❌ এরর', false); } }
            // 🗑 এক ব্রডকাস্ট ডিলিট — সব ইউজারের চ্যাট থেকেও মুছে যাবে
            async function bcastDelete(id) { if (!confirm('🗑 এই ব্রডকাস্টটি সব ইউজারের চ্যাট থেকে ডিলিট করবেন?')) return;
                try { const res = await fetch('/api/admin/broadcast/' + id, { method: 'DELETE' }); const d = await res.json();
                    if (d.ok) { allBcasts = allBcasts.filter(x => x._id !== id); renderBroadcasts(); showToast('🗑️ ডিলিট হচ্ছে — সব ইউজারের চ্যাট থেকেও মুছে যাবে (ব্যাকগ্রাউন্ডে)', true); } else showToast('❌ ' + (d.msg || 'ডিলিট হয়নি'), false); } catch(e) { showToast('❌ এরর', false); } }
            // 🗑 এক ক্লিকে সব ব্রডকাস্ট ডিলিট (মালিকের নির্দেশ)
            async function bcastDeleteAll() { if (!confirm('🗑 সব ব্রডকাস্ট এক ক্লিকে ডিলিট করবেন? সব ইউজারের চ্যাট থেকেও মুছে যাবে!')) return;
                try { const res = await fetch('/api/admin/broadcasts', { method: 'DELETE' }); const d = await res.json();
                    if (d.ok) { allBcasts = []; renderBroadcasts(); showToast('🗑️ ' + (d.count || 0) + 'টি ব্রডকাস্ট ডিলিট হচ্ছে — ব্যাকগ্রাউন্ডে সব ইউজারের চ্যাট থেকেও মুছে যাবে', true); } else showToast('❌ ' + (d.msg || 'ডিলিট হয়নি'), false); } catch(e) { showToast('❌ এরর', false); } }

            /* ═══ 🗑 রিকোয়েস্ট "সব ডিলিট" (মালিকের নতুন নির্দেশ): এক ক্লিকে সব মুভি-রিকোয়েস্ট মুছে যাবে ═══ */
            async function reqDeleteAll() { if (!confirm('🗑 সব মুভি রিকোয়েস্ট এক ক্লিকে ডিলিট করবেন? (আনডুন হবে না)')) return;
                try { const res = await fetch('/api/admin/requests', { method: 'DELETE' }); const d = await res.json();
                    if (d.ok) { allRequests = []; renderRequests(); showToast('🗑️ ' + (d.count || 0) + 'টি রিকোয়েস্ট ডিলিট হয়েছে', true); } else showToast('❌ ডিলিট হয়নি', false); } catch(e) { showToast('❌ এরর', false); } }

            /* ═══ BOOT ═══ */
            fetchStats(); fetchFunnel(); fetchConfig(); fetchMovies(); loadSeriesPerPage(); loadDisplaySettings(); loadPinned(); loadAdminContact();  // 🎬 সিরিজ পেজিনেশন + 🧭 ডিসপ্লে সেটিংস + 📌 পিন লিস্ট + 🎧 অ্যাডমিন কন্টাক্ট বুটে লোড
            setInterval(fetchStats, 60000); setInterval(fetchFunnel, 120000);
        </script>
    </body></html>'''
    # 💰 প্যানেলেও ETag-ক্যাশ — বারবার খুললেও ৩০৪ (খালি রেসপন্স), ব্যান্ডউইথ প্রায়-জিরো
    etag = '"' + hashlib.sha256(html_code.encode("utf-8")).hexdigest()[:32] + '"'
    _cc = "public, max-age=600, must-revalidate"
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": _cc})
    return HTMLResponse(html_code, headers={"ETag": etag, "Cache-Control": _cc})

@app.get("/api/admin/stats")
async def admin_stats(auth: bool = Depends(verify_admin)):
    now = datetime.datetime.utcnow(); today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    total_users = await db.users.count_documents({}); today_users = await db.users.count_documents({"joined_at": {"$gte": today_start}})
    # 💰 ব্যান্ডউইথ-সেভ: ইউজার-পিং এখন ৮ মিনিট পর পর, তাই "লাইভ" উইন্ডো ১ মিনিট → ১০ মিনিট
    active_ago = now - datetime.timedelta(minutes=10); active_users = await db.users.count_documents({"last_active": {"$gte": active_ago}})
    total_clicks_res = await db.movies.aggregate([{"$group": {"_id": None, "total": {"$sum": "$clicks"}}}]).to_list(1); total_clicks = total_clicks_res[0]["total"] if total_clicks_res else 0
    today_clicks = await db.user_unlocks.count_documents({"unlocked_at": {"$gte": today_start}})
    # 👁 ভিউ স্ট্যাট (রিপোর্ট ফিক্স #১): ডাউনলোড (clicks) আর ভিউ (views) এখন আলাদা —
    # total_views = সব পোস্টের মোট ভিউ, today_views = আজকের ইউনিক পোস্ট-ভিউ (movie_views লগ)
    total_views_res = await db.movies.aggregate([{"$group": {"_id": None, "total": {"$sum": "$views"}}}]).to_list(1); total_views = total_views_res[0]["total"] if total_views_res else 0
    today_views = await db.movie_views.count_documents({"day": now.strftime("%Y-%m-%d")})
    return {"total_users": total_users, "today_users": today_users, "active_users": active_users, "total_clicks": total_clicks, "today_clicks": today_clicks, "total_views": total_views, "today_views": today_views}

@app.get("/api/movies/trending")
async def get_trending_movies():
    try:
        now = datetime.datetime.utcnow()
        # 🔥 ৭ দিনের টপ ট্রেন্ডিং (মালিকের রিকোয়েস্ট: ২৪-ঘণ্টা উইন্ডো বাদ — আজকের আপলোডের সাথেই সেম মুভি চলে আসত):
        # গত ৭ দিনে সবচেয়ে বেশি দেখা মুভি (Top 10) — 🔞 অ্যাডাল্ট বাদ।
        # ৭ দিনেও যথেষ্ট মুভি না জমলে ফলব্যাক নিচে — তাই ট্রেন্ডিং স্লাইডার কখনো খালি দেখাবে না।
        since = now - datetime.timedelta(days=7)
        # 🛠 ফিক্স (মালিকের স্ক্রিনশট-২): আগে top-10 বাছাইয়ের পরে ডিডুপ-মার্জ হত — একই মুভির 480p/720p
        #    এন্ট্রি ভিউ কম থাকায় top-10-এ ঢুকত না → কার্ডে শুধু "1080p" (বা শুধু শেষ EP) দেখাত,
        #    বাকি কোয়ালিটি/এপিসোড হারিয়ে যেত। এখন ৪০টা ক্যান্ডিডেট এনে মার্জ → মার্জ-শেষে মোট ভিউ
        #    অনুযায়ী টপ ১০ — এক কার্ডেই সব কোয়ালিটি (480p • 720p • 1080p) + সব এপিসোড (EP 129-140)।
        movies = await db.movies.find({"created_at": {"$gte": since}, "$nor": ADULT_MATCH_OR}).sort("views", -1).limit(40).to_list(40)
        if len(movies) < 5:
            # 🛟 চূড়ান্ত ফলব্যাক: পুরনো অনেক মুভিতে created_at ফিল্ডই নেই — তাই তারিখ-ফিল্টার ছাড়াই
            # সর্বকালের টপ (views → clicks) দেখাই; নাহলে পুরনো ডাটাবেজে ট্রেন্ডিং কখনোই আসত না
            movies = await db.movies.find({"$nor": ADULT_MATCH_OR}).sort([("views", -1), ("clicks", -1)]).limit(40).to_list(40)

        # 🛠 ডিডুপ (মালিকের রিকোয়েস্ট): একই মুভি আলাদা আলাদা কোয়ালিটি-এন্ট্রি হিসেবে আপলোড হলে
        # (যেমন 480p এক এন্ট্রি, 1080p আরেক এন্ট্রি) ট্রেন্ডিং-এ সেম মুভি ২-৩ বার দেখাত —
        # এখন টাইটেল-গ্রুপ করে একবারই দেখাই (আজকের-আপলোড স্টাইল): ভিউ-টপ এন্ট্রির নাম/পোস্টার থাকে,
        # সব এন্ট্রির ভিউ/ক্লিক যোগ হয় আর কোয়ালিটি-ফাইলগুলো এক কার্ডে মার্জ হয়ে যায়
        groups, ordered = {}, []
        _t2g = {}  # 🛠 টাইটেল → গ্রুপ ম্যাপ (EP/পার্ট-ভ্যারিয়েন্ট টাইটেলও একই গ্রুপে)
        def _trend_key(t: str) -> str:
            # 🆕 ১৬শ রাউন্ড (স্ক্রিনশট-৭/৮): "Bachelor Point S05 EP 129-134" আর "EP 135-140" আলাদা
            # এন্ট্রি হলেও ট্রেন্ডিং-এ **একই মুভি/সিরিজ একবারই** — EP/পার্ট-সফিক্স ছাঁটা কী-তে গ্রুপ
            k = re.sub(r"\b(EPS?\.?|EPISODES?|PART|EP)\s*[\.\-:#]?\s*\d+\s*([-–—~টাa-zA-Z\d]*)?", "", str(t), flags=re.I)
            k = re.sub(r"\b(FULL|HD|HDTC|WEB\s?DL|WEB\s?RIP|MOVIE)\b", "", k, flags=re.I)
            k = re.sub(r"[\(\)\[\]\{\}]|\s+", " ", k).strip().upper()
            return k or str(t).strip().upper()
        for m in movies:
            key = _trend_key(m.get("title") or "")
            g = groups.get(key)
            if g is None:
                g = dict(m)
                g["files"] = list(m.get("files") or [])
                g["_views"] = m.get("views") or 0
                g["_clicks"] = m.get("clicks") or 0
                if key: groups[key] = g
                ordered.append(g)
            else:
                g["_views"] += m.get("views") or 0
                g["_clicks"] += m.get("clicks") or 0
                # 🛠 কোয়ালিটি-নরমালাইজ ডিডুপ: "1080p"/"1080P"/" 1080p " — একই কোয়ালিটি কার্ডে বারবার ঢুকবে না
                have = {re.sub(r"\s+", " ", str(f.get("quality") or "").strip()).lower() for f in g["files"]}
                for f in (m.get("files") or []):
                    _qn = re.sub(r"\s+", " ", str(f.get("quality") or "").strip()).lower()
                    if _qn and _qn not in have:
                        g["files"].append(f); have.add(_qn)
                ca, cb = g.get("created_at"), m.get("created_at")
                if cb and (not ca or cb > ca): g["created_at"] = cb
            _t2g[str(m.get("title") or "")] = g  # 🛠 সব টাইটেল-ভ্যারিয়েন্ট একই গ্রুপে ম্যাপ
        movies = ordered
        # 🛠 টাইটেল-ভিত্তিক ফিক্স (মালিকের রিকোয়েস্ট — "টাইটেল দিক দিয়ে দেখো"): একই মুভির 480p আগে
        #    আপলোড, 1080p পরে হলে ৭-দিনের ফিল্টারে পুরনো এন্ট্রি বাদ পড়ে কার্ডে শুধু একটা কোয়ালিটি
        #    (যেমন Pathaan-এ শুধু "1080p") দেখাত। এখন গ্রুপ-করা টাইটেলগুলোর **সব এন্ট্রি** ডাটাবেজ
        #    থেকে এনে কার্ডের ফাইল-লিস্ট পূর্ণ হয় → এক কার্ডেই 480p • 720p • 1080p + সব EP।
        #    র‍্যাংকিং আগের মতোই ৭ দিনের ভিউ-যোগফলে (কোন টাইটেল বেশি দেখা হয়েছে)।
        try:
            if _t2g:
                async for _d in db.movies.find({"title": {"$in": list(_t2g.keys())}}, {"title": 1, "quality": 1}):
                    _g = _t2g.get(str(_d.get("title") or ""))
                    if not _g: continue
                    _have = {re.sub(r"\s+", " ", str(f.get("quality") or "").strip()).lower() for f in _g["files"]}
                    _qn = re.sub(r"\s+", " ", str(_d.get("quality") or "").strip()).lower()
                    if _qn and _qn not in _have:
                        _g["files"].append({"id": str(_d["_id"]), "quality": str(_d.get("quality") or "").strip()}); _have.add(_qn)
        except Exception:
            pass
        # 🛠 মার্জ-শেষে র‍্যাংকিং: একই মুভির সব এন্ট্রির মোট ভিউ/ক্লিক দিয়ে টপ ১০ বাছাই —
        #    নাহলে বড়-ভিউয়ের এন্ট্রিগুলো মার্জ হওয়ার পর লিস্টে ফাঁকা জায়গা/কম ভিউয়ের কার্ড ঢুকে পড়ত
        movies.sort(key=lambda g: ((g.get("_views") or 0), (g.get("_clicks") or 0)), reverse=True)
        movies = movies[:10]
        for m in movies:
            m["views"] = m.pop("_views", m.get("views") or 0)
            m["clicks"] = m.pop("_clicks", m.get("clicks") or 0)
            try: m["files"] = sort_series_files(m["files"])
            except Exception: pass
            m["_id"] = str(m["_id"])
        return movies
    except Exception as e:
        return []

@app.get("/api/movies/recent")
async def get_recent_movies():
    try:
        # সবশেষে আপলোড করা ১০টি মুভি (created_at অনুযায়ী সর্ট করা)
        movies = await db.movies.find({"$nor": ADULT_MATCH_OR}).sort("created_at", -1).limit(10).to_list(10)
        for m in movies:
            m["_id"] = str(m["_id"])
        return movies
    except Exception as e:
        return []

@app.get("/api/admin/movies")
async def admin_movies(auth: bool = Depends(verify_admin)):
    movies = await db.movies.find({}).sort("created_at", -1).to_list(1000)
    for m in movies: m["_id"] = str(m["_id"])
    await attach_series_tags(movies)  # 🏷️ প্যানেলের টেবিল/এডিট মোডালে ট্যাগ দেখানোর জন্য
    return movies

@app.delete("/api/admin/movie/{movie_id}")
async def delete_movie(movie_id: str, auth: bool = Depends(verify_admin)):
    result = await db.movies.delete_one({"_id": ObjectId(movie_id)})
    if result.deleted_count == 1: return {"ok": True}
    raise HTTPException(status_code=404, detail="Movie not found")

@app.post("/api/user/ping")
async def user_ping(request: Request):
    # 💰 ব্যান্ডউইথ-সেভ: রেসপন্সে কোনো বডি নেই (204) — প্রতি পিং-এ খরচ মাত্র কয়েক ডজন বাইট হেডার
    try:
        body = await request.json()
        user_id = body.get("user_id")
        if user_id:
            await db.users.update_one({"user_id": user_id}, {"$set": {"last_active": datetime.datetime.utcnow()}})
    except Exception:
        pass
    return Response(status_code=204)

@app.put("/api/admin/movie/{movie_id}")
async def update_movie(movie_id: str, movie_data: dict = Body(...), auth: bool = Depends(verify_admin)):
    # 🏷️ ট্যাগ (নতুন ফিচার): পুরো সিরিজের (একই টাইটেল) উপর প্রযোজ্য — series_tags কালেকশনে সেভ,
    # মুভি ডকে লেখা হয় না। সেভ করলেই সব ইউজারের কাছে সাথে সাথে দেখা যায় (লিস্ট API-তে এমবেড)।
    doc = await db.movies.find_one({"_id": ObjectId(movie_id)})
    had_tag = "tag" in movie_data
    if had_tag:
        title_for_tag = (movie_data.get("title") or "").strip() or (doc.get("title", "") if doc else "")
        if title_for_tag:
            tag = (str(movie_data["tag"]) or "").strip().upper()
            if tag in ("NEW", "END"): await db.series_tags.update_one({"title": title_for_tag}, {"$set": {"tag": tag}}, upsert=True)
            else: await db.series_tags.delete_one({"title": title_for_tag})
        movie_data = {k: v for k, v in movie_data.items() if k != "tag"}

    # খালি ভ্যালু ফিল্টার করা
    update_data = {k: v for k, v in movie_data.items() if v is not None and v != ""}

    # 🛠 ক্যাটাগরি-ফিক্স (মালিকের সবচেয়ে জরুরি রিকোয়েস্ট): একই মুভির 480p/720p আলাদা আপলোড = একাধিক ডক।
    # আগে এডিট শুধু ১টা ডকে বসাত — পুরনো ডকের পুরনো ক্যাটাগরি-লিস্টই লিস্ট-API-র $first-এ দেখাত
    # (হোম কার্ডে ৪টার জায়গায় ১টা ক্যাটাগরি)। এখন টাইটেল/পোস্টার/ক্যাটাগরি একই টাইটেলের সব ডকে বসে।
    did_shared = False
    current_title = ((doc.get("title") if doc else "") or "").strip()
    if update_data.get("title") and current_title and update_data["title"].strip() != current_title:
        new_title = update_data["title"].strip()
        await db.movies.update_many({"title": current_title}, {"$set": {"title": new_title}})
        update_data.pop("title", None)
        current_title = new_title
        did_shared = True
    shared = {k: update_data[k] for k in ("photo_id", "categories", "ads_required") if k in update_data}
    if shared and current_title:
        r2 = await db.movies.update_many({"title": current_title}, {"$set": shared})
        did_shared = did_shared or r2.modified_count > 0
        for k in shared: update_data.pop(k, None)

    # 🆕 মালিকের ১১শ রাউন্ড: অ্যাডস-আনলক সুইচ (ads_unlock) — True/False হলে পুরো টাইটেল-গ্রুপে শেয়ারড,
    # null/অটো হলে ফিল্ড মুছে দেওয়া হয় (সার্ভারের অটো-নিয়ম: ৩+ কোয়ালিটিতে অ্যাডস-অপশন চালু)
    if "ads_unlock" in update_data:
        _au = update_data.pop("ads_unlock")
        if _au is None:
            await db.movies.update_many({"title": current_title} if current_title else {"_id": ObjectId(movie_id)}, {"$unset": {"ads_unlock": ""}})
        else:
            await db.movies.update_many({"title": current_title} if current_title else {"_id": ObjectId(movie_id)}, {"$set": {"ads_unlock": bool(_au)}})

    # ডাটাবেস আপডেট (বাকি ফিল্ড — যেমন quality — এই ডকেই)
    result = await db.movies.update_one({"_id": ObjectId(movie_id)}, {"$set": update_data}) if update_data else None

    if (result and result.modified_count > 0) or did_shared or had_tag:
        return {"ok": True, "message": "Movie updated successfully"}
    raise HTTPException(status_code=400, detail="Failed to update movie")

# 🏷️ সিরিজ ট্যাগ (NEW/END) — অ্যাডমিন প্যানেল/বট থেকে সেট/সরানো; পুরো সিরিজ (একই টাইটেল) একটাই ট্যাগ
@app.get("/api/admin/series-tag")
async def get_series_tag(title: str = "", auth: bool = Depends(verify_admin)):
    t = await db.series_tags.find_one({"title": title})
    return {"ok": True, "title": title, "tag": (t.get("tag", "") if t else "")}

@app.post("/api/admin/series-tag")
async def set_series_tag(data: dict = Body(...), auth: bool = Depends(verify_admin)):
    title = (data.get("title") or "").strip()
    tag = (data.get("tag") or "").strip().upper()
    if not title: raise HTTPException(status_code=400, detail="title required")
    if tag not in ("NEW", "END", ""): raise HTTPException(status_code=400, detail="tag must be NEW/END/empty")
    if tag: await db.series_tags.update_one({"title": title}, {"$set": {"tag": tag}}, upsert=True)
    else: await db.series_tags.delete_one({"title": title})

# 🎧 অ্যাডমিন কন্টাক্ট (Request-এর পাশের ৪-অপশন সাপোর্ট-মেনু) — পাবলিক রিড + অ্যাডমিন রাইট;
# ইউজারনেম অ্যাডমিন প্যানেল থেকে বা বট কমান্ড /setcontact দিয়ে যেকোনো সময় বদলানো যায়
@app.get("/api/contact")
async def get_admin_contact():
    s = await db.settings.find_one({"id": "admin_contact"})
    u = ((s.get("value") if s else "") or "").strip().lstrip("@")
    return {"ok": True, "username": u or "bdlatestmovie_bot"}

@app.put("/api/admin/contact")
async def set_admin_contact(data: dict = Body(...), auth: bool = Depends(verify_admin)):
    u = ((data.get("username") or "")).strip().lstrip("@")
    if not u: raise HTTPException(status_code=400, detail="username required")
    await db.settings.update_one({"id": "admin_contact"}, {"$set": {"value": u}}, upsert=True)
    return {"ok": True, "username": u}
    return {"ok": True, "title": title, "tag": tag}

# 🎬 সিরিজ পেজিনেশন সেটিং — ডাউনলোড পপ-আপে প্রতি পেজে কতগুলো এপিসোড দেখাবে
@app.post("/api/admin/series-per-page")
async def set_series_per_page(value: int = Body(..., embed=True), auth: bool = Depends(verify_admin)):
    v = min(50, max(1, int(value)))
    await db.settings.update_one({"id": "series_per_page"}, {"$set": {"value": v}}, upsert=True)
    return {"ok": True, "value": v}

# 🧭 ডিসপ্লে সেটিংস (নতুন — মালিকের নির্দেশ): ডাউনলোড লিস্টের ডিফল্ট ক্রম (Oldest/Newest first),
# কম্বাইন্ড/কম্বো ফাইল সবার নিচে নাকি উপরে, আর নতুন EP দিলে ২৪ ঘণ্টার জন্য অটো-উল্টানো চালু/বন্ধ
@app.get("/api/admin/display-settings")
async def get_display_settings(auth: bool = Depends(verify_admin)):
    o = await get_setting("series_default_order", "old")
    c = await get_setting("combo_position", "bottom")
    a = await get_setting("auto_flip_on_new", True)
    return {"ok": True,
            "series_default_order": "new" if str(o).lower() == "new" else "old",
            "combo_position": "top" if str(c).lower() == "top" else "bottom",
            "auto_flip_on_new": False if str(a).lower() in ("false", "0", "off", "no") else bool(a)}

@app.post("/api/admin/display-settings")
async def set_display_settings(d: dict = Body(...), auth: bool = Depends(verify_admin)):
    order = str(d.get("series_default_order") or "old").lower()
    combo = str(d.get("combo_position") or "bottom").lower()
    await db.settings.update_one({"id": "series_default_order"}, {"$set": {"value": "new" if order == "new" else "old"}}, upsert=True)
    await db.settings.update_one({"id": "combo_position"}, {"$set": {"value": "top" if combo == "top" else "bottom"}}, upsert=True)
    if d.get("auto_flip_on_new") is not None:
        await db.settings.update_one({"id": "auto_flip_on_new"}, {"$set": {"value": bool(d["auto_flip_on_new"])}}, upsert=True)
    return {"ok": True}

# ==========================================
# 🎬 সিরিজ পেজিনেশন + 🏷️ সিরিজ ট্যাগ (নতুন ফিচার — আগের সব কমান্ড অক্ষত)
# ==========================================
@dp.message(Command("setseriespage"))
async def set_series_page_cmd(m: types.Message):
    # ডাউনলোড পপ-আপে প্রতি পেজে কতগুলো এপিসোড দেখাবে — শুধু অ্যাডমিন বদলাতে পারে
    if m.from_user.id not in admin_cache: return
    try: v = int(m.text.split(maxsplit=1)[1].strip())
    except: return await m.answer("⚙️ লিখুন: <code>/setseriespage 10</code> (১-৫০ এর মধ্যে যেকোনো সংখ্যা)\n\nএটা ঠিক করে দিলে সিরিজের এপিসোড পেজে পেজে ভাগ হয়ে দেখাবে — ইউজাররা চিপ বা তীর বাটন চেপে পেজ সুইচ করবে।", parse_mode="HTML")
    v = min(50, max(1, v))
    await db.settings.update_one({"id": "series_per_page"}, {"$set": {"value": v}}, upsert=True)
    await m.answer(f"✅ সেভ হয়েছে! এখন থেকে সিরিজে প্রতি পেজে <b>{v}</b> গোটা এপিসোড দেখাবে — ইউজাররা পেজ সুইচ করে বাকিগুলো দেখবে।", parse_mode="HTML")

# 🎧 অ্যাডমিন কন্টাক্ট — /setcontact @username (নিজের টেলিগ্রাম ইউজারনেম বা লাইভ-চ্যাট বটের username;
# অ্যাপের Request-এর পাশের 🎧 বাটনের ৪-অপশন মেনু এই অ্যাকাউন্টে মেসেজ খোলে), /contactinfo = বর্তমান সেটিং
@dp.message(Command("setcontact"))
async def set_contact_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    parts = (m.text or "").split()
    if len(parts) < 2:
        return await m.answer("🎧 লিখুন: <code>/setcontact @your_username</code>\n\nএটা অ্যাপের Request-এর পাশের 🎧 বাটনের ৪-অপশন মেনুর অ্যাডমিন ইউজারনেম — ইউজাররা অপশনে চাপ দিলে এই অ্যাকাউন্টে সরাসরি মেসেজ খুলবে। নিজের ইউজারনেম বা যেকোনো লাইভ-চ্যাট বটের username দিতে পারেন। বর্তমান সেটিং দেখতে: /contactinfo\n\n(অ্যাডমিন প্যানেলের সেটিংস থেকেও বদলানো যায়)", parse_mode="HTML")
    u = parts[1].strip().lstrip("@")
    await db.settings.update_one({"id": "admin_contact"}, {"$set": {"value": u}}, upsert=True)
    await m.answer(f"✅ অ্যাডমিন কন্টাক্ট সেট হয়েছে: <b>@{u}</b>\n\nঅ্যাপে Request-এর পাশের 🎧 বাটনের ৪টা অপশন এখন এই অ্যাকাউন্টে মেসেজ খুলবে। 🎧", parse_mode="HTML")

@dp.message(Command("contactinfo"))
async def contact_info_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    s = await db.settings.find_one({"id": "admin_contact"})
    u = ((s.get("value") if s else "") or "").strip().lstrip("@") or "bdlatestmovie_bot"
    await m.answer(f"🎧 বর্তমান অ্যাডমিন কন্টাক্ট: <b>@{u}</b>\n\nবদলাতে: <code>/setcontact @new_username</code>", parse_mode="HTML")

# 🏷️ সিরিজ ট্যাগ (NEW/END) — শুধু অ্যাডমিন: /settag দিয়ে সিরিজ খুঁজে ইনলাইন বাটনে ট্যাগ সেট
TAG_PENDING = {}  # {admin_id: [সার্চে পাওয়া টাইটেল লিস্ট]} — callback_data 64 বাইট লিমিট এড়াতে টাইটেল মেমোরিতে রাখা

@dp.message(Command("settag"))
async def set_tag_cmd(m: types.Message):
    if m.from_user.id not in admin_cache: return
    parts = (m.text or "").split(maxsplit=1)
    q = parts[1].strip() if len(parts) > 1 else ""
    if not q:
        return await m.answer(
            "🏷️ <b>সিরিজ ট্যাগ সেটিং</b>\n\n✍️ লিখুন: <code>/settag সিরিজের নাম</code>\nযেমন: <code>/settag Bachelor Point</code>\n\n"
            "🆕 <b>NEW</b> = নতুন যোগ হয়েছে — ডাউনলোড পপ-আপে সবুজ ব্যাজ\n"
            "🏁 <b>END</b> = সিরিজ শেষ — ডাউনলোড পপ-আপে হলুদ ব্যাজ\n\n"
            "🌐 অ্যাডমিন প্যানেলের Edit মোডাল থেকেও সেট করা যায়।",
            parse_mode="HTML")
    docs = await db.movies.find({"title": {"$regex": re.escape(q), "$options": "i"}}).to_list(200)
    titles = list(dict.fromkeys(d["title"] for d in docs if d.get("title")))[:6]
    if not titles:
        return await m.answer("⚠️ এই নামে কোনো সিরিজ/মুভি পাওয়া যায়নি। নামের অংশ দিয়ে আবার চেষ্টা করুন।", parse_mode="HTML")
    TAG_PENDING[m.from_user.id] = titles
    rows = [[types.InlineKeyboardButton(text=f"🎬 {t[:38]}", callback_data=f"tagpick_{i}")] for i, t in enumerate(titles)]
    await m.answer(f"🎯 <b>{len(titles)} টা ম্যাচ পাওয়া গেছে</b> — কোনটার ট্যাগ বদলাবেন?",
                   reply_markup=types.InlineKeyboardMarkup(inline_keyboard=rows), parse_mode="HTML")

@dp.callback_query(F.data.startswith("tagpick_"))
async def tag_pick_callback(c: types.CallbackQuery):
    if c.from_user.id not in admin_cache: return
    try: idx = int(c.data.split("_", 1)[1]); titles = TAG_PENDING.get(c.from_user.id, []); title = titles[idx]
    except Exception: return await c.answer("⚠️ আবার /settag দিন", show_alert=True)
    cur = await db.series_tags.find_one({"title": title}); cur_tag = cur.get("tag", "") if cur else ""
    TAG_PENDING[c.from_user.id] = [title]
    kb = types.InlineKeyboardMarkup(inline_keyboard=[
        [types.InlineKeyboardButton(text="🆕 NEW (নতুন যোগ হয়েছে)", callback_data="tagset_0_NEW")],
        [types.InlineKeyboardButton(text="🏁 END (সিরিজ শেষ)", callback_data="tagset_0_END")],
        [types.InlineKeyboardButton(text="❌ ট্যাগ সরিয়ে ফেলো", callback_data="tagset_0_OFF")],
    ])
    cur_text = f"বর্তমান ট্যাগ: <b>{cur_tag}</b>" if cur_tag else "বর্তমানে কোনো ট্যাগ নেই"
    await c.message.edit_text(f"🎬 <b>{title}</b>\n\n{cur_text}\n\n👇 কোন ট্যাগ বসাবেন সিলেক্ট করুন:", reply_markup=kb, parse_mode="HTML")
    await c.answer()

@dp.callback_query(F.data.startswith("tagset_"))
async def tag_set_callback(c: types.CallbackQuery):
    if c.from_user.id not in admin_cache: return
    try:
        _, idx, tag = c.data.split("_", 2); title = TAG_PENDING[c.from_user.id][int(idx)]
    except Exception: return await c.answer("⚠️ আবার /settag দিন", show_alert=True)
    tag = tag.upper()
    if tag in ("NEW", "END"): await db.series_tags.update_one({"title": title}, {"$set": {"tag": tag}}, upsert=True)
    else:
        tag = ""; await db.series_tags.delete_one({"title": title})
    icon = "🆕" if tag == "NEW" else ("🏁" if tag == "END" else "🗑️")
    await c.message.edit_text(f"{icon} <b>{title}</b>\n\n✅ ট্যাগ সেভ হয়েছে: <b>{tag or 'কোনো ট্যাগ নেই'}</b>\n\nওয়েব অ্যাপে সাথে সাথেই সব ইউজার দেখতে পাবে।", parse_mode="HTML")
    await c.answer("✅ সেভ হয়েছে!")

# ==========================================
# Get Photo ID for Admin Panel — শুধু /newphoto কমান্ড দিলেই চলবে
# ==========================================
# 🛡️ আগে যেকোনো ছবি পাঠালেই সাথে সাথে File ID দিত — ওইটা আপলোডের পোস্টার-স্টেপ ঢুকে পড়ত।
# এখন শুধু /newphoto কমান্ড দিলে ছবি চাওয়া হবে, তারপর ছবি পাঠালেই আইডি দিবে — আপলোড ফ্লো আর ঝামেলা করবে না।
@dp.message(Command("newphoto"))
async def newphoto_cmd(m: types.Message, state: FSMContext):
    if m.from_user.id not in admin_cache: return
    await state.set_state(AdminStates.waiting_for_photoid)
    await m.answer("📸 এবার আপনার <b>ছবিটা (Photo)</b> পাঠান — আমি এর File ID বানিয়ে দিব (Admin Panel-এর 'Poster Photo ID' বক্সে পেস্ট করার জন্য)।\n\nবাতিল করতে /cancel লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_photoid, F.photo)
async def receive_photoid(m: types.Message, state: FSMContext):
    file_id = m.photo[-1].file_id
    await state.clear()
    await m.answer(
        f"🖼️ <b>New Photo File ID:</b>\n\n<code>{file_id}</code>\n\n✅ এই আইডিটি কপি করে Admin Panel এর 'Poster Photo ID' বক্সে পেস্ট করুন।",
        parse_mode="HTML"
    )

@dp.message(AdminStates.waiting_for_photoid)
async def fallback_photoid(m: types.Message):
    await m.answer("⚠️ শুধুমাত্র <b>ছবি (Photo)</b> পাঠান, অথবা বাতিল করতে /cancel লিখুন।", parse_mode="HTML")

# ==========================================
# 🛡️ স্ট্যাবিলিটি-লেয়ার ৩: ফাইনাল ক্যাচ-অল হ্যান্ডলার
# ⚠️ এই দুটি হ্যান্ডলার অবশ্যই সব-শেষে রাখতে হবে (নিচের সব হ্যান্ডলারের পরে) —
#    আগে রাখলে ওপরের হ্যান্ডলারগুলো আর কাজ করবে না।
#
# ১) মেসেজ-ক্যাচ-অল: অ্যাডমিন কোনো প্রসেসের মাঝে অপ্রত্যাশিত কিছু (ফাইল/ছবি/স্টিকার)
#    পাঠালে আগে বট পুরোপুরি চুপ হয়ে যেত → মালিক ভাবত "বট আটকে গেছে"।
#    এখন বট নিজেই বলবে কোন ধাপে আটকে আছেন + কীভাবে বের হবেন।
# ২) কলব্যাক-ক্যাচ-অল: পুরনো/মেয়াদোত্তীর্ণ বাটনে চাপলে আগে অসীম স্পিনার ঘুরত
#    ("বাটন কাজ করছে না")। এখন বট সাথে সাথে উত্তর দেবে।
# ==========================================
@dp.message(lambda m: m.chat.type == "private" and m.from_user.id in admin_cache)
async def admin_state_catchall(m: types.Message, state: FSMContext):
    st = await state.get_state()
    if st is None:
        # কোনো প্রসেস চালু নেই — টেক্সট হলে admin_search_movies আগেই সামলে নিয়েছে,
        # ভিডিও/ডকুমেন্ট হলে receive_movie_file শুরু করে দিয়েছে; এখানে আসে শুধু ছবি/স্টিকার ইত্যাদি
        if m.photo or m.sticker or m.audio or m.video_note:
            await m.answer("💡 নতুন মুভি আপলোড শুরু করতে <b>ভিডিও/ডকুমেন্ট ফাইল</b> পাঠান — প্রসেস নিজে থেকেই শুরু হয়ে যাবে।", parse_mode="HTML")
        return
    step = st.split(":")[-1].replace("waiting_for_", "").replace("_", " ")
    hint = {
        "ntype": "উপরের বাটন থেকে <b>মুভি / ওয়েব সিরিজ</b> বেছে নিন (বাকি ফাইল এখনই একসাথে পাঠানো যাবে)",
        "photo": "এই ধাপে <b>পোস্টার ছবি</b> পাঠান (না দিতে চাইলে <b>/skip</b>)",
        "title": "এই ধাপে <b>মুভি/সিরিজের নাম</b> লিখুন",
        "quality": "এই ধাপে <b>কোয়ালিটি/এপিসোড</b> লিখুন",
        "more file": "এই ধাপে <b>পরবর্তী ভিডিও/ডকুমেন্ট ফাইল</b> পাঠান (একসাথে যত খুশি দেওয়া যাবে)",
        "more files auto": "এই ধাপে <b>আরও ভিডিও/ডকুমেন্ট ফাইল</b> পাঠান (একসাথে যত খুশি দেওয়া যাবে); সব শেষ হলে <b>পরবর্তীতে যান</b> বাটনে চাপুন",
        "more quality": "এই ধাপে <b>কোয়ালিটি/এপিসোড</b> লিখুন",
        "year": "এই ধাপে <b>রিলিজ সাল</b> লিখুন",
        "cats": "<b>ক্যাটাগরি বাটনে ক্লিক</b> করুন",
        "bcast": "ব্রডকাস্টের <b>মেসেজটি</b> পাঠান",
        "reply": "যে ইউজারকে উত্তর দিবেন <b>সেই মেসেজটি</b> লিখুন",
        "upc photo": "<b>আপকামিং-পোস্টার ছবি</b> পাঠান",
        "upc title": "<b>আপকামিং মুভির নাম</b> লিখুন",
        "upc date": "<b>রিলিজ ডেট</b> লিখুন",
    }.get(step, "ওই ধাপের নির্দেশনা অনুযায়ী মেসেজ দিন")
    await m.answer(
        f"⚠️ আপনি এখন <b>{step}</b> ধাপে আছেন — {hint}।\n\n"
        f"🔄 নতুন আপলোড শুরু করতে চাইলে আগে <b>/cancel</b> দিন, তারপর ফাইল পাঠান।\n"
        f"❌ সব বাতিল করতে <b>/cancel</b> অথবা <b>/start</b> দিন।", parse_mode="HTML")

@dp.callback_query()
async def stale_callback_catchall(c: types.CallbackQuery):
    # 🛡️ যেকোনো পুরনো/অবৈধ বাটনেও উত্তর যাবে — স্পিনার আর অসীম ঘুরবে না
    try:
        await c.answer("⚠️ এই বাটনটি এখন আর কাজ করছে না (প্রসেস বদলে গেছে বা বট রিস্টার্ট হয়েছে)। নতুন করে শুরু করতে /start দিন।", show_alert=True)
    except Exception: pass

# ==========================================
# 9. Main Web App UI
# ==========================================
@app.get("/", response_class=HTMLResponse)
async def web_ui(request: Request):
    dl_cfg = await db.settings.find_one({"id": "direct_links"}); direct_links = dl_cfg.get('links', []) if dl_cfg else []; dl_json = json.dumps(direct_links)
    adl_cfg = await db.settings.find_one({"id": "adult_direct_links"}); adult_direct_links = adl_cfg.get('links', []) if adl_cfg else []; adl_json = json.dumps(adult_direct_links)

    html_code = '''
    <!DOCTYPE html>
    <html lang="bn">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no">
        <title>Movie Box</title>
        <script src="https://telegram.org/js/telegram-web-app.js"></script>
        <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css">
        <style>
            @import url('https://fonts.googleapis.com/css2?family=Inter:wght@300;400;500;600;700;800;900&display=swap');
            * { margin: 0; padding: 0; box-sizing: border-box; }
            body { background: #0f172a; font-family: 'Inter', sans-serif; color: #fff; overscroll-behavior-y: none; transition: background 0.3s; } 
            body.oled-mode { background: #000000; }
            #welcomeScreen { position: fixed; top:0; left:0; width:100%; height:100%; background: #0f172a; z-index: 99999; display: flex; flex-direction: column; align-items: center; justify-content: center; transition: opacity 0.8s ease; }
            #welcomeScreen.hide { opacity: 0; visibility: hidden; }
            .ws-brand { font-size: 48px; font-weight: 900; background: linear-gradient(45deg, #ff416c, #ff4b2b); -webkit-background-clip: text; -webkit-text-fill-color: transparent; animation: pulse 1.5s infinite; }
            .ws-bn { font-size: 22px; color: #CBD5E1; font-weight: 600; margin-top: 10px; opacity: 0; animation: fadeUp 1s 0.5s forwards; text-shadow: 0 1px 8px rgba(0,0,0,0.5); }
            /* ⏳ এন্ট্রি-পেজে ছোট লোডিং-স্পিনার — স্ক্রিন ফাঁকা লাগে না, ইউজার বোঝে অ্যাপ লোড হচ্ছে */
            .ws-spinner { width: 32px; height: 32px; border: 3px solid rgba(167, 139, 250, 0.25); border-top-color: #A78BFA; border-radius: 50%; margin-top: 28px; animation: wsSpin 0.9s linear infinite; }
            @keyframes wsSpin { to { transform: rotate(360deg); } }
            @keyframes pulse { 0% { transform: scale(1); } 50% { transform: scale(1.05); } 100% { transform: scale(1); } }
            @keyframes fadeUp { to { opacity: 1; transform: translateY(-10px); } }
            header { display: flex; justify-content: flex-start; align-items: center; padding: 12px 15px; border-bottom: 1px solid #1e293b; position: sticky; top: 0; background: rgba(15, 23, 42, 0.95); backdrop-filter: blur(10px); z-index: 1000; cursor: pointer; }
            body.oled-mode header { background: rgba(0, 0, 0, 0.95); border-color: #1a1a1a; }
            .logo { display: flex; align-items: center; font-size: 24px; font-weight: 900; background: linear-gradient(45deg, #ff416c, #ff4b2b); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
            .page-section { display: none; padding-bottom: 96px; }  /* 🛠 নেভ-বারের নিচে শেষ লাইন ঢাকা পড়ত — পর্যাপ্ত padding */
            .page-section.active { display: block; }
            .cat-row { display: flex; flex-wrap: wrap; gap: 8px; padding: 15px; }
            .cat-chip { background: #1e293b; padding: 6px 12px; border-radius: 18px; white-space: nowrap; cursor: pointer; border: 1px solid #ef4444; font-weight: 700; font-size: 11px; transition: 0.3s; color: #cbd5e1; }
            .cat-chip.active { background: linear-gradient(45deg, #ef4444, #dc2626); border-color: #ef4444; color: white; box-shadow: 0 0 12px rgba(239, 68, 68, 0.4); }
            /* 📢 কুইক-লিংক (টেলিগ্রাম জয়েন + 18+) — ছোট, নজরকাড়া বাটন-জোড়া */
            .quick-links { display: flex; gap: 8px; padding: 10px 15px 0; }
            .ql-btn { flex: 1; border: none; color: #fff; font-weight: 800; font-size: 12px; padding: 8px 6px; border-radius: 11px; cursor: pointer; display: flex; align-items: center; justify-content: center; gap: 6px; font-family: 'Inter', sans-serif; letter-spacing: 0.2px; }
            .ql-btn:active { transform: scale(0.96); }
            .ql-tg { background: linear-gradient(135deg, #3B82F6, #8B5CF6); box-shadow: 0 3px 10px rgba(99, 102, 241, 0.3); }
            .ql-18 { background: #7F1D1D; box-shadow: 0 3px 10px rgba(127, 29, 29, 0.35); }  /* 🛠 মালিকের স্পেক: উজ্জ্বল লালের বদলে গাঢ় লাল-বাদামি + বাটন ছোট — নজরকাড়া কম */
            .movie-list { padding: 0 15px; display: flex; flex-direction: column; gap: 15px; }
            
            /* ✅ STATIC RAINBOW BORDER STYLE (No Animation) */
            .movie-card { 
                display: flex; 
                flex-direction: column; 
                background: #0f172a; 
                border-radius: 16px; 
                overflow: hidden; 
                cursor: pointer; 
                transition: 0.3s; 
                position: relative; 
                z-index: 1;
                border: none; 
            }
            body.oled-mode .movie-card { background: #000; }
            .movie-card:active { transform: scale(0.98); }
            
            /* Static Beautiful Gradient Border */
            .movie-card::before {
                content: "";
                position: absolute;
                inset: -3px; /* Border thickness */
                z-index: -1;
                /* Theme matching Gradient (Red to Orange to Purple) */
                background: linear-gradient(45deg, #ff416c, #ff4b2b, #ff8c00, #b91c1c);
                border-radius: 18px; /* Slightly larger than card radius */
            }

            .movie-card img { width: 100%; aspect-ratio: 16/9; object-fit: cover; display: block; }
            .movie-overlay { position: absolute; bottom: 0; left: 0; width: 100%; background: linear-gradient(to top, rgba(0,0,0,0.95) 0%, transparent 100%); padding: 40px 10px 10px 10px; }
            .movie-title { font-size: 14px; font-weight: 700; color: #fff; margin-bottom: 6px; white-space: normal; line-height: 1.45; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
            .movie-info { padding: 10px 12px 12px; background: rgba(30,41,59,0.55); }
            body.oled-mode .movie-info { background: rgba(10,10,10,0.65); }
            .movie-cats { display: flex; flex-wrap: wrap; gap: 5px; }
            .movie-cat-tag { background: rgba(239, 68, 68, 0.8); padding: 3px 8px; border-radius: 6px; font-size: 10px; font-weight: 600; color: #fff; }
            .fav-btn { position: absolute; top: 8px; left: 8px; background: rgba(0, 0, 0, 0.78); border: 1px solid rgba(255, 255, 255, 0.18); width: 30px; height: 30px; border-radius: 50%; color: white; font-size: 14px; cursor: pointer; display: flex; align-items: center; justify-content: center; z-index: 10; }  /* 🛠 হার্টের ব্যাকগ্রাউন্ড আরও গাঢ় — ছবিতে স্পষ্ট */
            .fav-btn.active { color: #ef4444; }
            .admin-view-badge {
                position: absolute;
                bottom: 8px;
                right: 8px;
                background: rgba(0,0,0,0.8);
                color: #fbbf24; /* Gold */
                padding: 2px 6px;
                border-radius: 4px;
                font-size: 10px;
                font-weight: 800;
                z-index: 10;
                border: 1px solid #fbbf24;
                display: flex;
                align-items: center;
                gap: 3px;
            }
            /* 🔞 অ্যাডাল্ট কার্ড ব্লার (১৮+ ভেরিফাই না-করা ইউজারের জন্য): আসল পোস্টার ঝাপসা + গাঢ় আবরণ + লাল "18+ 🔒" ব্যাজ;
               ভেরিফাই করা ইউজার এই ক্লাসগুলো পায় না — কার্ড একদম স্বাভাবিক দেখায় */
            .adult-blur-img { filter: blur(14px) brightness(.5) saturate(.7); transform: scale(1.15); }
            .adult-lock-overlay { position: absolute; top: 0; left: 0; width: 100%; height: 100%; background: rgba(2,6,23,0.45); display: flex; align-items: center; justify-content: center; z-index: 5; overflow: hidden; }
            .adult-18-badge { background: #ef4444; color: #fff; font-weight: 900; font-size: 15px; letter-spacing: 1px; padding: 9px 20px; border-radius: 999px; border: 2px solid rgba(255,255,255,.28); box-shadow: 0 4px 16px rgba(239,68,68,.55); white-space: nowrap; }
            /* 🔧 ফ্লোটিং বাটন ডান দিকে, ছোট (42px) আর একটু উপরে — নিচের কনটেন্ট ঢেকে দেয় না */
            /* 🧹 .floating-btn/.btn-tg/.btn-18 — ভাসমান বাটন দুটো বাদ (মালিকের নির্দেশ) */

            /* 💰 স্টিকি টপ অ্যাড বার (ছোট 320x50) — শুধু হোম ট্যাবে দেখাবে, header-এর ঠিক নিচে ফিক্সড */
            #topAdBar { position: fixed; left: 0; width: 100%; z-index: 900; background: rgba(15, 23, 42, 0.97); backdrop-filter: blur(8px); border-bottom: 1px solid #1e293b; padding: 5px 0; text-align: center; display: none; }
            body.oled-mode #topAdBar { background: rgba(0, 0, 0, 0.97); border-color: #1a1a1a; }
            #topAdBar.show { display: block; }
            #topAdBar iframe { display: inline-block; }

            /* 🎯 অ্যাড গেট ও সাকসেস মোডাল সব মোডালের উপরে — ডাউনলোড পপ-আপের পেছনে খুলে
               ইউজার আটকে যাওয়ার বাগ এখন নেই */
            #adModal { z-index: 4000; }
            #newUserModal { z-index: 4100; }
            /* 📡 "Sending File..." ফুল-স্ক্রিন ওভারলে (মালিকের স্ক্রিনশট অনুযায়ী): লাল স্পিনার + লাল টাইটেল + সাদা সাব-টেক্সট।
               অ্যাডের ১০ সেকেন্ড শেষ হতেই / ডাউনলোড চাপতেই এই স্ক্রিন আসবে, তারপর বট অটোমেটিক ইউজারকে বট-চ্যাটে নিয়ে যাবে। */
            #sendingOverlay { display: none; position: fixed; top: 0; left: 0; width: 100%; height: 100%; z-index: 5000; background: rgba(2, 6, 23, 0.94); backdrop-filter: blur(6px); flex-direction: column; align-items: center; justify-content: center; text-align: center; padding: 24px; }
            .sending-spinner { width: 64px; height: 64px; border-radius: 50%; border: 6px solid rgba(239, 68, 68, 0.18); border-top-color: #ef4444; animation: sendspin 0.9s linear infinite; }
            @keyframes sendspin { to { transform: rotate(360deg); } }
            .sending-title { color: #ef4444; font-weight: 800; font-size: 22px; margin-top: 20px; }
            .sending-sub { color: #e2e8f0; font-size: 14px; margin-top: 8px; max-width: 300px; line-height: 1.5; }
            .sending-open-btn { display: none; margin-top: 22px; background: linear-gradient(45deg, #ff416c, #ff4b2b); color: #fff; border: none; border-radius: 10px; padding: 12px 26px; font-size: 15px; font-weight: 700; cursor: pointer; }
            .bottom-nav { position: fixed; bottom: 0; left: 0; width: 100%; background: rgba(15, 23, 42, 0.95); backdrop-filter: blur(10px); border-top: 1px solid #1e293b; display: flex; justify-content: space-around; padding: 10px 0; z-index: 1000; }
            body.oled-mode .bottom-nav { background: rgba(0, 0, 0, 0.95); border-color: #1a1a1a; }
            .nav-item { display: flex; flex-direction: column; align-items: center; color: #94A3B8; font-size: 12px; font-weight: 600; cursor: pointer; border: none; background: none; }  /* 🛠 ইনঅ্যাক্টিভ এখন উজ্জ্বল (মালিকের স্পেক: #94A3B8) */
            .nav-item i { font-size: 20px; margin-bottom: 3px; }
            .nav-item.active { color: #ef4444; }
            .modal { position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.85); display: none; align-items: flex-end; justify-content: center; z-index: 3000; }
            .modal-content { background: #1e293b; width: 100%; max-width: 400px; padding: 25px; border-radius: 20px 20px 0 0; max-height: 90vh; overflow-y: auto; position: relative; }
            body.oled-mode .modal-content { background: #000000; }
            /* ✅ VIDEO DETAILS PAGE — ফুল পোস্টার + এনগেজমেন্ট (লাইক/ভোট/শেয়ার/সেভ) */
            .detail-img-full { width: 100%; max-height: 460px; object-fit: contain; background: #000; border-radius: 12px; display: block; }
            .details-topbar { display: flex; align-items: center; gap: 12px; padding: 12px 15px 4px 15px; }
            .details-topbar-title { font-size: 18px; font-weight: 800; color: #fff; }
            .back-btn { background: #1e293b; border: none; color: #fff; width: 36px; height: 36px; min-width: 36px; border-radius: 50%; font-size: 15px; cursor: pointer; display: flex; align-items: center; justify-content: center; }
            .details-body { padding: 8px 15px 20px 15px; }
            .details-body .detail-title { font-size: 20px; font-weight: 800; margin: 12px 0 4px 0; line-height: 1.35; }
            /* ═══ মালিকের ১০ম রাউন্ড — মুভি-পেজ রিডিজাইন (রেফারেন্স-লেআউট, আমাদের স্টাইল) ═══ */
            .poster-overlay-actions { position: absolute; top: 10px; left: 10px; right: 10px; display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; z-index: 3; }
            .pov-btn { display: inline-flex; align-items: center; gap: 6px; background: rgba(10, 14, 26, 0.78); color: #E2E8F0; border: 1px solid rgba(148, 163, 184, 0.35); border-radius: 999px; padding: 7px 13px; font-size: 12px; font-weight: 800; cursor: pointer; backdrop-filter: blur(6px); font-family: 'Hind Siliguri', 'Inter', sans-serif; transition: transform .15s ease; }
            .pov-btn:active { transform: scale(0.95); }
            .pov-save.saved { background: rgba(239, 68, 68, 0.85); border-color: rgba(239, 68, 68, 0.9); color: #fff; }
            .pov-share { background: linear-gradient(135deg, #2DD4BF, #0EA5E9); border-color: rgba(45, 212, 191, 0.8); color: #04202B; font-weight: 900; }
            .detail-chip-row { display: flex; flex-wrap: wrap; gap: 8px; margin: 12px 0 6px 0; }
            .folder-cat-chip { display: inline-flex; align-items: center; gap: 6px; background: linear-gradient(135deg, rgba(139, 92, 246, 0.25), rgba(59, 130, 246, 0.12)); border: 1px solid rgba(168, 85, 247, 0.6); color: #DDD6FE; border-radius: 999px; padding: 5px 12px; font-size: 11.5px; font-weight: 800; }
            .detail-views-line { display: flex; align-items: center; flex-wrap: wrap; gap: 7px; color: #94A3B8; font-size: 12.5px; margin: 2px 0 12px 0; }
            .detail-views-line b { color: #E2E8F0; }
            .dvl-item { display: inline-flex; align-items: center; gap: 5px; }
            .dvl-dot { color: #475569; }
            .dvl-sub { color: #64748B; font-size: 11px; }
            .sound-help-box { display: flex; align-items: center; gap: 10px; width: 100%; text-align: left; background: linear-gradient(135deg, rgba(251, 191, 36, 0.14), rgba(251, 191, 36, 0.05)); border: 1px solid rgba(251, 191, 36, 0.55); color: #FDE68A; border-radius: 14px; padding: 12px 14px; font-size: 12.5px; cursor: pointer; margin-bottom: 12px; font-family: 'Hind Siliguri', 'Inter', sans-serif; }
            .sound-help-box span { flex: 1; }
            .unlock-banner { background: linear-gradient(135deg, rgba(236, 72, 153, 0.2), rgba(168, 85, 247, 0.14)); border: 1px solid rgba(236, 72, 153, 0.55); border-radius: 16px; padding: 13px 14px; margin-bottom: 14px; }
            .unlock-banner.unlocked { background: linear-gradient(135deg, rgba(16, 185, 129, 0.18), rgba(16, 185, 129, 0.08)); border-color: rgba(16, 185, 129, 0.55); color: #A7F3D0; display: flex; align-items: center; gap: 8px; font-weight: 800; font-size: 12.5px; }
            .unlock-head { display: flex; align-items: center; gap: 8px; color: #FBCFE8; font-size: 13px; }
            .unlock-bar { height: 8px; background: rgba(148, 163, 184, 0.18); border-radius: 999px; margin: 10px 0; overflow: hidden; }
            .unlock-fill { height: 100%; background: linear-gradient(90deg, #EC4899, #A855F7); border-radius: 999px; transition: width .4s ease; }
            .unlock-btns { display: grid; grid-template-columns: 1fr 1fr; gap: 9px; }
            .unlock-ad-btn { background: linear-gradient(135deg, #EC4899, #A855F7); color: #fff; border: none; border-radius: 12px; padding: 11px 10px; font-weight: 900; font-size: 12px; cursor: pointer; font-family: 'Hind Siliguri', 'Inter', sans-serif; }
            .unlock-ad-btn:disabled { opacity: 0.7; }
            .unlock-coin-btn { background: linear-gradient(135deg, #F59E0B, #D97706); color: #FFF8E1; border: none; border-radius: 12px; padding: 11px 10px; font-weight: 900; font-size: 12px; cursor: pointer; font-family: 'Hind Siliguri', 'Inter', sans-serif; }
            .unlock-sub { color: #8B9BC4; font-size: 10.5px; margin-top: 9px; }
            .dl-sec-head { display: flex; align-items: center; gap: 8px; font-weight: 900; font-size: 14px; color: #E2E8F0; margin: 4px 0 10px 0; }
            .share-poster-banner { display: flex; align-items: center; justify-content: center; gap: 9px; width: 100%; background: linear-gradient(135deg, rgba(16, 185, 129, 0.16), rgba(16, 185, 129, 0.06)); border: 1px solid rgba(16, 185, 129, 0.55); color: #A7F3D0; border-radius: 14px; padding: 13px 14px; font-size: 12.5px; font-weight: 800; cursor: pointer; margin: 14px 0; font-family: 'Hind Siliguri', 'Inter', sans-serif; }
            .ai-story-box { background: rgba(35, 43, 59, 0.65); border: 1px solid rgba(196, 181, 253, 0.35); border-radius: 16px; padding: 13px 14px; margin: 2px 0 14px 0; }
            .ai-story-head { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
            .ai-story-title { color: #C4B5FD; font-weight: 900; font-size: 13px; display: inline-flex; align-items: center; gap: 7px; }
            .ai-story-title em { font-style: normal; color: #8B9BC4; font-weight: 700; font-size: 10.5px; }
            .ai-story-btn { background: linear-gradient(135deg, #6366F1, #8B5CF6); color: #fff; border: none; border-radius: 999px; padding: 8px 15px; font-weight: 900; font-size: 12px; cursor: pointer; white-space: nowrap; font-family: 'Hind Siliguri', 'Inter', sans-serif; }
            .ai-lang-row { display: flex; gap: 8px; margin-top: 11px; }
            .ai-lang-chip { flex: 1; background: rgba(148, 163, 184, 0.12); border: 1px solid rgba(148, 163, 184, 0.3); color: #94A3B8; border-radius: 999px; padding: 7px 10px; font-size: 11.5px; font-weight: 800; cursor: pointer; font-family: 'Hind Siliguri', 'Inter', sans-serif; }
            .ai-lang-chip.active { background: linear-gradient(135deg, rgba(99, 102, 241, 0.35), rgba(139, 92, 246, 0.3)); border-color: rgba(139, 92, 246, 0.7); color: #EDE9FE; }
            .ai-story-body { color: #CBD5E1; font-size: 12.8px; line-height: 1.8; margin-top: 11px; }
            .ai-story-body p { margin: 0 0 9px 0; }
            .ai-story-loading { color: #8B9BC4; font-size: 12px; text-align: center; padding: 8px 0; }
            /* 🔇 সাউন্ড-সমাধান মোডাল */
            .sh-title { display: flex; align-items: center; gap: 9px; font-weight: 900; font-size: 16px; color: #7DD3FC; margin-bottom: 10px; }
            .sh-warn { background: linear-gradient(135deg, rgba(251, 191, 36, 0.14), rgba(251, 191, 36, 0.05)); border: 1px solid rgba(251, 191, 36, 0.5); color: #FDE68A; border-radius: 12px; padding: 11px 13px; font-size: 12px; line-height: 1.7; }
            .sh-steps { background: rgba(16, 185, 129, 0.08); border: 1px solid rgba(16, 185, 129, 0.4); border-radius: 12px; padding: 11px 13px; margin-top: 10px; }
            .sh-step-title { color: #6EE7B7; font-weight: 900; font-size: 12.5px; margin-bottom: 8px; }
            .sh-step { display: flex; gap: 8px; color: #CBD5E1; font-size: 12px; line-height: 1.7; margin-bottom: 6px; }
            .sh-num { background: #10B981; color: #fff; border-radius: 999px; width: 18px; height: 18px; display: inline-flex; align-items: center; justify-content: center; font-size: 10.5px; flex-shrink: 0; margin-top: 3px; }
            .sh-btns { display: grid; grid-template-columns: 1fr 1fr; gap: 9px; margin-top: 13px; }
            .sh-btn { display: inline-flex; align-items: center; justify-content: center; gap: 7px; border-radius: 12px; padding: 11px 10px; font-weight: 900; font-size: 12px; text-decoration: none; }
            .sh-vlc { background: linear-gradient(135deg, #F97316, #EA580C); color: #fff; }
            .sh-mx { background: linear-gradient(135deg, #2563EB, #38BDF8); color: #fff; }
            .sh-note { color: #8B9BC4; font-size: 10.5px; text-align: center; margin-top: 10px; }
            .stats-row-wa { display: grid; grid-template-columns: repeat(4, 1fr); gap: 8px; margin: 14px 0; }
            .stat-box-wa { background: #1e293b; border: 1px solid #334155; border-radius: 12px; padding: 10px 4px; display: flex; flex-direction: column; align-items: center; gap: 4px; font-size: 10px; font-weight: 700; color: #94a3b8; letter-spacing: 0.5px; }
            body.oled-mode .stat-box-wa { background: #0a0a0a; border-color: #1a1a1a; }
            .stat-box-wa b { color: #fff; font-size: 15px; }
            .stat-box-wa i { font-size: 16px; }
            .act-row { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-bottom: 10px; }
            .act-btn { padding: 13px; border-radius: 12px; font-weight: 800; font-size: 14px; border: none; cursor: pointer; display: flex; align-items: center; justify-content: center; gap: 8px; font-family: 'Inter', sans-serif; }
            .act-btn:active { transform: scale(0.97); }
            .act-like { background: rgba(239,68,68,0.12); border: 1px solid rgba(239,68,68,0.5); color: #f87171; }
            .act-like.liked { background: linear-gradient(45deg,#ef4444,#b91c1c); color: #fff; border-color: #ef4444; }
            .act-dl { background: #fff; color: #000; }
            .act-save { background: rgba(251,191,36,0.12); border: 1px solid rgba(251,191,36,0.5); color: #fbbf24; }
            .act-save.saved { background: linear-gradient(45deg,#f59e0b,#b45309); color: #fff; border-color: #f59e0b; }
            .act-share { background: rgba(56,189,248,0.12); border: 1px solid rgba(56,189,248,0.5); color: #38bdf8; }
            /* 🗳️ রেটিং পোল — রেফারেন্স ডিজাইন হুবহু: প্রোগ্রেস হেডার + অপশন কার্ড (Must Watch/Good/Average) */
            .poll-wrap { margin: 16px 0 30px; }
            .poll-header { background: #232b3b; border: 1px solid #2f3a4f; border-radius: 16px; padding: 14px 16px; margin-bottom: 12px; }
            body.oled-mode .poll-header { background: #0a0a0a; border-color: #1a1a1a; }
            .poll-track { height: 10px; background: #3a4356; border-radius: 999px; overflow: hidden; }
            .poll-bar { height: 100%; width: 0%; background: #22d3ee; border-radius: 999px; transition: width .8s cubic-bezier(.22,1,.36,1); box-shadow: 0 0 10px rgba(34,211,238,.55); }
            .poll-headline { margin-top: 10px; font-size: 15px; color: #e2e8f0; }
            .poll-headline b { font-size: 18px; color: #fff; margin-right: 4px; }
            .poll-votes { margin-top: 4px; font-size: 13px; color: #94a3b8; }
            .poll-opt { display: flex; align-items: center; gap: 12px; padding: 13px 14px; border-radius: 16px; border: 1.5px solid transparent; margin-bottom: 10px; cursor: pointer; opacity: 0; transform: translateY(14px); animation: pollIn .45s cubic-bezier(.22,1,.36,1) forwards; transition: border-color .25s ease, box-shadow .25s ease; }
            .poll-opt:active { transform: scale(.985) !important; }
            @keyframes pollIn { to { opacity: 1; transform: translateY(0); } }
            .poll-opt.must { background: rgba(34,197,94,.14); border-color: rgba(34,197,94,.28); }
            .poll-opt.good { background: rgba(56,189,248,.13); border-color: rgba(56,189,248,.26); }
            .poll-opt.avg { background: rgba(245,158,11,.13); border-color: rgba(245,158,11,.26); }
            .poll-check { width: 26px; height: 26px; min-width: 26px; border-radius: 9px; border: 3px solid; display: flex; align-items: center; justify-content: center; font-size: 13px; color: transparent; transition: background .25s ease, color .25s ease, transform .25s cubic-bezier(.34,1.56,.64,1); }
            .poll-opt.must .poll-check { border-color: #22c55e; }
            .poll-opt.good .poll-check { border-color: #38bdf8; }
            .poll-opt.avg .poll-check { border-color: #f59e0b; }
            .poll-emoji { width: 46px; height: 46px; min-width: 46px; border-radius: 13px; display: flex; align-items: center; justify-content: center; font-size: 24px; }
            .poll-opt.must .poll-emoji { background: rgba(34,197,94,.28); }
            .poll-opt.good .poll-emoji { background: rgba(56,189,248,.26); }
            .poll-opt.avg .poll-emoji { background: rgba(245,158,11,.26); }
            .poll-txt { flex: 1; min-width: 0; }
            .poll-title { font-weight: 800; font-size: 16px; color: #fff; }
            .poll-sub { font-size: 12.5px; color: #cbd5e1; margin-top: 1px; }
            .poll-count { width: 46px; height: 46px; min-width: 46px; border-radius: 50%; display: flex; align-items: center; justify-content: center; font-weight: 800; font-size: 15px; color: #fff; }
            .poll-opt.must .poll-count { background: #16a34a; }
            .poll-opt.good .poll-count { background: #0284c7; }
            .poll-opt.avg .poll-count { background: #d97706; }
            /* ✅ ভোট দেওয়া অবস্থা — চেক ভরা + কার্ড গ্লো (ভোট উঠানো যায় না, শুধু বদলানো যায়) */
            .poll-opt.voted { box-shadow: 0 6px 18px rgba(0,0,0,.3); }
            .poll-opt.must.voted { border-color: #22c55e; }
            .poll-opt.good.voted { border-color: #38bdf8; }
            .poll-opt.avg.voted { border-color: #f59e0b; }
            .poll-opt.voted .poll-check { color: #fff; }
            .poll-opt.must.voted .poll-check { background: #22c55e; }
            .poll-opt.good.voted .poll-check { background: #38bdf8; }
            .poll-opt.avg.voted .poll-check { background: #f59e0b; }
            /* 🎬 পোল অ্যানিমেশন — ইমোজি বাউন্স + ব্যাজ পপ */
            .poll-emoji.bounce { animation: emojiBounce .5s cubic-bezier(.34,1.56,.64,1); }
            @keyframes emojiBounce { 0% { transform: scale(1); } 35% { transform: scale(1.3) rotate(-6deg); } 70% { transform: scale(.95) rotate(4deg); } 100% { transform: scale(1); } }
            .poll-count.pop { animation: countPop .45s cubic-bezier(.34,1.56,.64,1); }
            @keyframes countPop { 0% { transform: scale(1); } 40% { transform: scale(1.35); } 100% { transform: scale(1); } }
            .poll-note { font-size: 11.5px; color: #64748b; text-align: center; margin-top: 4px; line-height: 1.5; }
            /* 🧩 হোম ফিড কার্ড ব্যাজ + ফিড ব্যানার */
            .part-badge { position: absolute; top: 8px; right: 8px; background: linear-gradient(45deg,#10b981,#059669); color: #fff; font-size: 10px; font-weight: 800; padding: 4px 8px; border-radius: 6px; z-index: 6; display: flex; align-items: center; gap: 4px; box-shadow: 0 2px 6px rgba(0,0,0,0.4); }
            .views-badge { position: absolute; bottom: 8px; left: 8px; background: rgba(0,0,0,0.75); color: #fff; font-size: 10px; font-weight: 700; padding: 3px 8px; border-radius: 6px; z-index: 6; display: flex; align-items: center; gap: 4px; }
            .feed-ad-wrap { display: flex; justify-content: center; margin: 2px 0; }

            /* ✨ ইউনিক এনগেজমেন্ট অ্যানিমেশন (লাইক বার্স্ট + কাউন্ট বাম্প + পোল এন্ট্রি) */
            .burst-heart { position: fixed; pointer-events: none; z-index: 9999; animation: heartFly .85s ease-out forwards; }
            @keyframes heartFly {
                0% { transform: translate(0,0) scale(.5); opacity: 1; }
                70% { opacity: .9; }
                100% { transform: translate(var(--tx), var(--ty)) scale(1.35); opacity: 0; }
            }
            .like-pop { animation: likePop .35s cubic-bezier(.2,2.2,.4,1); }
            @keyframes likePop { 0% { transform: scale(1); } 45% { transform: scale(1.18); } 100% { transform: scale(1); } }
            .act-like.liked { animation: likeGlow .6s ease; }
            @keyframes likeGlow { 0% { box-shadow: 0 0 0 0 rgba(239,68,68,.55); } 100% { box-shadow: 0 0 0 14px rgba(239,68,68,0); } }
            .stat-box-wa b.bump { animation: countBump .4s ease; display: inline-block; }
            @keyframes countBump { 0% { transform: scale(1); } 40% { transform: scale(1.45); color: #fbbf24; } 100% { transform: scale(1); } }
            .page-section .details-body > * { animation: fadeUpIn .35s ease both; }
            @keyframes fadeUpIn { from { opacity: 0; transform: translateY(10px); } to { opacity: 1; transform: translateY(0); } }

            /* ⬇ ডাউনলোড হিন্ট + অ্যানিমেটেড তীর — ইউজার সহজে বুঝবে কোথায় ডাউনলোড হবে */
            .dl-hint { background: linear-gradient(45deg, rgba(56,189,248,.14), rgba(59,130,246,.08)); border: 1px dashed #38bdf8; color: #7dd3fc; font-size: 12.5px; font-weight: 600; padding: 10px 14px; border-radius: 12px; margin: 10px 0 4px 0; display: flex; align-items: center; gap: 8px; }
            .dl-hint b { color: #fff; }
            .dl-hand { animation: handPoint .9s ease-in-out infinite; margin-right: 2px; font-size: 17px; }
            @keyframes handPoint { 0%, 100% { transform: translateX(0); } 50% { transform: translateX(5px); } }
            .act-dl { animation: dlPulse 2.2s ease-in-out infinite; }
            @keyframes dlPulse { 0%, 100% { box-shadow: 0 0 0 0 rgba(56,189,248,.4); } 50% { box-shadow: 0 0 0 9px rgba(56,189,248,0); } }
            .detail-title { font-size: 22px; font-weight: 800; margin-bottom: 5px; }
            .detail-meta { color: #94a3b8; font-size: 14px; margin-bottom: 15px; }
            .close-icon { position: absolute; top: 12px; right: 15px; width: 32px; height: 32px; border-radius: 50%; background: rgba(0,0,0,0.6); color: #fff; font-size: 18px; display: flex; align-items: center; justify-content: center; cursor: pointer; border: none; }
            /* 🎯 কোয়ালিটি বাটন — বড়, পপ-আপ স্টাইল, পপ-আপ খুললে সুন্দর এন্ট্রি অ্যানিমেশন */
            .dl-file-btn { display: flex; align-items: center; justify-content: space-between; width: 100%; padding: 16px 18px; font-size: 15px; background: linear-gradient(135deg, #1e293b, #0f172a); border: 1px solid #3b82f6; color: white; font-weight: 800; border-radius: 14px; margin-bottom: 12px; cursor: pointer; box-shadow: 0 6px 18px rgba(0,0,0,.45); animation: filePop .3s ease both; }
            body.oled-mode .dl-file-btn { background: linear-gradient(135deg, #161616, #050505); border-color: #3b82f6; }
            .dl-file-btn:active { transform: scale(.97); }
            .dl-file-btn i { color: #60a5fa; font-size: 20px; }
            .dl-file-btn .dl-chev { font-size: 12px; color: #64748b; }
            .dl-file-btn.unlocked { border-color: #10b981; background: linear-gradient(135deg, rgba(16,185,129,.16), #0f172a); }
            .dl-file-btn.unlocked i { color: #10b981; }
            @keyframes filePop { from { opacity: 0; transform: translateY(10px) scale(.95); } to { opacity: 1; transform: none; } }

            /* 🔥 রিয়েল অ্যানিমেশন লেয়ার (নতুন ফিচার): শিমার সুইপ + লক পালস + আনলকড গ্লো — ইমোজি নয়, সব CSS; আগের সব স্টাইল অক্ষত */
            .dl-file-btn { position: relative; overflow: hidden; transition: transform .18s ease, box-shadow .18s ease, border-color .18s ease; }
            .dl-file-btn::after { content: ''; position: absolute; top: 0; left: -130%; width: 55%; height: 100%; background: linear-gradient(105deg, transparent, rgba(255,255,255,.10), transparent); transform: skewX(-18deg); animation: dlShimmer 3.4s ease-in-out infinite; pointer-events: none; }
            .dl-file-btn.unlocked::after { background: linear-gradient(105deg, transparent, rgba(16,185,129,.18), transparent); animation-duration: 2.4s; }
            .dl-file-btn:hover { transform: translateY(-2px); box-shadow: 0 10px 26px rgba(59,130,246,.25); }
            .dl-file-btn.unlocked:hover { box-shadow: 0 10px 26px rgba(16,185,129,.28); }
            .dl-file-btn i { animation: lockPulse 2.6s ease-in-out infinite; }
            .dl-file-btn.unlocked i { animation: unlockGlow 2.6s ease-in-out infinite; }
            @keyframes dlShimmer { 0% { left: -130%; } 55% { left: 140%; } 100% { left: 140%; } }
            @keyframes lockPulse { 0%, 100% { transform: scale(1); } 50% { transform: scale(1.16); } }
            @keyframes unlockGlow { 0%, 100% { text-shadow: 0 0 3px rgba(16,185,129,.25); } 50% { text-shadow: 0 0 12px rgba(16,185,129,.85); } }

            /* 🎬 সিরিজ পেজিনেশন (নতুন ফিচার): ডাউনলোড পপ-আপের ভিতরে এপিসোড পেজ চিপ + ‹ › তীর + ⇅ ক্রম-টগল */
            .ep-pagination { display: flex; align-items: center; gap: 8px; margin: 4px 0 10px; }
            .ep-chip-row { flex: 1; display: flex; gap: 6px; overflow-x: auto; scrollbar-width: none; padding: 2px; }
            .ep-chip-row::-webkit-scrollbar { display: none; }
            .ep-page-chip { flex-shrink: 0; padding: 7px 12px; border-radius: 999px; border: 1px solid #3b82f6; background: transparent; color: #93c5fd; font-weight: 700; font-size: 12px; cursor: pointer; white-space: nowrap; transition: all .18s ease; }
            .ep-page-chip.active { background: linear-gradient(45deg, #3b82f6, #2563eb); color: #fff; border-color: #3b82f6; animation: chipGlow 2.8s ease-in-out infinite; }
            @keyframes chipGlow { 0%, 100% { box-shadow: 0 4px 14px rgba(59,130,246,.35); } 50% { box-shadow: 0 4px 20px rgba(59,130,246,.6); } }
            .ep-nav-btn { flex-shrink: 0; width: 34px; height: 34px; border-radius: 50%; border: 1px solid #3b82f6; background: transparent; color: #93c5fd; cursor: pointer; font-size: 12px; transition: all .18s ease; }
            .ep-nav-btn:hover:not(:disabled) { background: rgba(59,130,246,.15); }
            .ep-nav-btn:disabled { opacity: .35; cursor: default; }
            .ep-order-btn { flex-shrink: 0; padding: 8px 12px; border-radius: 999px; border: 1px solid #3b82f6; background: rgba(59,130,246,.08); color: #93c5fd; font-weight: 700; font-size: 11.5px; cursor: pointer; white-space: nowrap; transition: all .18s ease; display: flex; align-items: center; gap: 6px; }
            .ep-order-btn:hover { background: rgba(59,130,246,.18); transform: translateY(-1px); }
            .ep-page-indicator { text-align: center; font-size: 12px; color: #94a3b8; margin: 2px 0 10px; }
            .ep-page-indicator i { color: #60a5fa; }
            body.oled-mode .ep-page-chip, body.oled-mode .ep-nav-btn, body.oled-mode .ep-order-btn { border-color: #2f5faf; }
            /* 🏷️ NEW/END ট্যাগ ব্যাজ — শুধু ডাউনলোড পপ-আপে (পোস্টার কার্ডে দেখানো হয় না — মালিকের নির্দেশ) */
            .ep-tag-badge { position: absolute; top: 8px; right: 12px; padding: 2.5px 9px; border-radius: 999px; font-size: 10px; font-weight: 800; letter-spacing: .6px; box-shadow: 0 3px 8px rgba(0,0,0,.45); animation: badgePop .35s cubic-bezier(.2,.9,.3,1.4) both; z-index: 2; }
            .ep-tag-badge.tag-new { background: linear-gradient(135deg, #10b981, #059669); color: #fff; }
            .ep-tag-badge.tag-end { background: linear-gradient(135deg, #f59e0b, #d97706); color: #1e293b; }
            @keyframes badgePop { from { opacity: 0; transform: scale(.5); } to { opacity: 1; transform: scale(1); } }
            @media (prefers-reduced-motion: reduce) { .dl-file-btn, .dl-file-btn i, .dl-file-btn::after, .ep-page-chip.active, .ep-tag-badge { animation: none !important; } }

            /* 🤖 সাকসেস মোডালের "বটে গিয়ে ফাইল নিন" বাটন — লেখা মাঝখানে, সবুজ গ্লো পালস */
            .bot-go-btn { display: flex; align-items: center; justify-content: center; gap: 8px; width: 100%; padding: 16px 18px; font-size: 15.5px; font-weight: 800; color: white; background: linear-gradient(135deg, #10b981, #059669); border: none; border-radius: 14px; cursor: pointer; margin-top: 14px; animation: filePop .35s ease both, greenPulse 2s ease-in-out .5s infinite; box-shadow: 0 6px 18px rgba(16,185,129,.3); }
            .bot-go-btn i { font-size: 20px; animation: handPoint 1s ease-in-out infinite; }
            @keyframes greenPulse { 0%, 100% { box-shadow: 0 0 0 0 rgba(16,185,129,.45); } 50% { box-shadow: 0 0 0 10px rgba(16,185,129,0); } }

            /* 🔙 অ্যাড পেজে ব্যাক বাটন — ভুল কোয়ালিটিতে ক্লিক করলে ফিরে গিয়ে ঠিকটা বেছে নেওয়া যায় */
            .ad-back-btn { width: 100%; margin-top: 10px; padding: 10px; font-size: 13px; font-weight: 700; color: #94a3b8; background: transparent; border: 1px dashed #475569; border-radius: 10px; cursor: pointer; display: flex; align-items: center; justify-content: center; gap: 6px; }
            .ad-back-btn:active { transform: scale(.97); color: #fff; border-color: #94a3b8; }
            .age-box { text-align: center; }
            .age-btn { width: 100%; padding: 15px; border-radius: 12px; font-weight: 700; border: none; font-size: 16px; cursor: pointer; margin-top: 15px; }
            .age-yes { background: #ef4444; color: white; }
            .age-no { background: #334155; color: white; }
            /* 🎬 অ্যাড মোডাল — নতুন ডিজাইন: পপ-ইন, গ্লো বার, পালসিং আইকন, শাইন, ভাইব্রেট তীর */
            .ad-box { text-align: center; padding: 24px 18px; position: relative; overflow: hidden; background: linear-gradient(165deg, #16213b 0%, #101a2e 55%, #0c1526 100%); border: 1px solid rgba(251,191,36,.22); border-radius: 18px; box-shadow: 0 18px 50px rgba(0,0,0,.55), 0 0 34px rgba(251,146,60,.14); animation: adPopIn .45s cubic-bezier(.34,1.4,.64,1) both; }
            @keyframes adPopIn { from { opacity: 0; transform: translateY(-22px) scale(.93); } to { opacity: 1; transform: none; } }
            .ad-glowbar { position: absolute; top: 0; left: 0; right: 0; height: 4px; background: linear-gradient(90deg, #f59e0b, #ef4444, #8b5cf6, #f59e0b); background-size: 300% 100%; animation: adGlowSlide 3.5s linear infinite; }
            @keyframes adGlowSlide { from { background-position: 0% 0; } to { background-position: 300% 0; } }
            .ad-icon { width: 68px; height: 68px; margin: 2px auto 10px; font-size: 34px; line-height: 68px; border-radius: 50%; background: radial-gradient(circle at 32% 28%, #fde68a, #f59e0b 62%, #d97706); box-shadow: 0 6px 18px rgba(245,158,11,.35); position: relative; animation: adIconBob 2.2s ease-in-out infinite; }
            .ad-icon::after { content: ''; position: absolute; inset: -7px; border-radius: 50%; border: 2px solid rgba(251,191,36,.55); animation: adIconPulse 1.8s ease-out infinite; }
            @keyframes adIconPulse { from { transform: scale(.85); opacity: .9; } to { transform: scale(1.35); opacity: 0; } }
            @keyframes adIconBob { 0%, 100% { transform: translateY(0) rotate(-3deg); } 50% { transform: translateY(-5px) rotate(3deg); } }
            .ad-title { font-size: 23px; font-weight: 900; margin-bottom: 14px; letter-spacing: .5px; background: linear-gradient(90deg, #fbbf24, #f97316, #fbbf24); background-size: 200% auto; -webkit-background-clip: text; background-clip: text; color: transparent; animation: adTitleFlow 2.8s linear infinite; }
            @keyframes adTitleFlow { to { background-position: 200% center; } }
            .ad-box-orange { background: linear-gradient(135deg, #ea580c, #f97316); color: white; padding: 12px 14px; border-radius: 12px; margin-bottom: 10px; font-weight: 800; font-size: 14px; position: relative; overflow: hidden; box-shadow: 0 6px 16px rgba(234,88,12,.3); }
            .ad-box-orange::before { content: ''; position: absolute; top: 0; left: -80%; width: 55%; height: 100%; background: linear-gradient(100deg, transparent, rgba(255,255,255,.35), transparent); transform: skewX(-20deg); animation: adShine 2.6s ease-in-out infinite; }
            @keyframes adShine { 0% { left: -80%; } 55%, 100% { left: 130%; } }
            .ad-box-black { background: rgba(2,6,23,.75); border: 1px dashed #475569; color: #e2e8f0; padding: 12px 14px; border-radius: 12px; margin-bottom: 18px; font-size: 13.5px; line-height: 1.75; text-align: left; }
            /* 🔇 ভাইব্রেট-নোট নেই (মালিকের নির্দেশ): "সহজ নিয়ম" লেখাটা দুই মোডাল থেকেই সরানো হয়েছে —
   টাইমার শেষ হলে ফোন কাঁপে **বটের 🔔 নোটিফিকেশন দিয়ে** (সার্ভার থেকে ঠিক ১টা মেসেজ) — ফিরে এলে/ডেলিভারিতে কাঁপে না */
            .ad-action-btn { width: 100%; padding: 15px; border-radius: 12px; font-weight: 800; border: none; font-size: 16px; cursor: pointer; margin-bottom: 10px; transition: transform .15s ease; }
            .ad-action-btn:active { transform: scale(.96); }
            .btn-ad-open { background: linear-gradient(135deg, #f97316 0%, #ea580c 55%, #dc2626 100%); color: white; font-size: 17px; font-weight: 900; letter-spacing: .4px; position: relative; overflow: hidden; box-shadow: 0 8px 22px rgba(234,88,12,.42); animation: adBtnBreathe 2s ease-in-out infinite; }
            @keyframes adBtnBreathe { 0%, 100% { box-shadow: 0 8px 22px rgba(234,88,12,.42); } 50% { box-shadow: 0 8px 30px rgba(234,88,12,.62); } }
            .btn-ad-open::before { content: ''; position: absolute; top: 0; left: -80%; width: 50%; height: 100%; background: linear-gradient(100deg, transparent, rgba(255,255,255,.38), transparent); transform: skewX(-20deg); animation: adShine 2.2s ease-in-out infinite; }
            /* 👉 তীর আইকন — লেবেলের পাশে সবসময় থাকবে (innerText বদলালেও হারাবে না), ভাইব্রেট করবে */
            .btn-ad-open::after { content: '↗'; display: inline-block; margin-left: 10px; font-size: 19px; animation: adArrowVibe 1.1s ease-in-out infinite; }
            @keyframes adArrowVibe { 0%, 100% { transform: translate(0,0) rotate(0deg); } 20% { transform: translate(2px,-2px) rotate(9deg); } 40% { transform: translate(-2px,2px) rotate(-9deg); } 60% { transform: translate(2px,1px) rotate(7deg); } 80% { transform: translate(-2px,-1px) rotate(-6deg); } }
            .btn-ad-unlock { background: linear-gradient(135deg, #10b981, #059669); color: white; box-shadow: 0 6px 18px rgba(16,185,129,.35); animation: greenPulse 1.8s infinite; }
            .btn-ad-tryagain { background: linear-gradient(135deg, #ef4444, #dc2626); color: white; }
            .search-box { padding: 12px 15px 15px; }  /* 🛠 বাটন-জোড়া ও সার্চ-বক্সের মাঝে ১২px গ্যাপ (লেগে ছিল) */
            .search-input { width: 100%; padding: 14px; border-radius: 12px; border: none; outline: none; background: #1e293b; color: #fff; font-size: 15px; border: 1px solid rgba(167, 139, 250, 0.35); }
            .search-input::placeholder { color: #94A3B8; opacity: 1; }  /* 🛠 মালিকের স্পেক: প্লেসহোল্ডার আর ঝাপসা নয় */
            body.oled-mode .search-input { background: #0a0a0a; border-color: #1a1a1a; }
            .profile-card { background: #1e293b; margin: 15px; border-radius: 16px; padding: 20px; border: 1px solid #334155; }
            body.oled-mode .profile-card { background: #0a0a0a; border-color: #1a1a1a; }
            .profile-action-btn { display: block; width: 100%; padding: 14px; border-radius: 12px; font-weight: 700; text-align: center; margin-bottom: 10px; border: none; color: white; text-decoration: none; cursor: pointer; font-size: 15px; transition: 0.2s; }
            .profile-action-btn:active { transform: scale(0.97); }
            .btn-dark-mode { background: #334155; display: flex; align-items: center; justify-content: center; gap: 10px; }
            .btn-fb { background: #1877F2; }
            .btn-main-ch { background: #24A1DE; }
            .btn-18-ch { background: #ef4444; }
            .btn-sax-grp { background: #8B5CF6; }
            .skeleton { background: #1e293b; border-radius: 12px; height: 160px; position: relative; overflow: hidden; }
            .skeleton::after { content: ""; position: absolute; top: 0; left: 0; width: 100%; height: 100%; background: linear-gradient(90deg, transparent, rgba(255,255,255,0.05), transparent); animation: shimmer 1.5s infinite; }
            @keyframes shimmer { 0% { transform: translateX(-100%); } 100% { transform: translateX(100%); } }
            .join-channel-btn { display: block; width: 100%; padding: 15px; border-radius: 12px; background: #24A1DE; color: white; font-weight: 700; text-decoration: none; font-size: 16px; text-align: center; margin-top: 15px; margin-bottom: 10px; box-shadow: 0 4px 10px rgba(36, 161, 222, 0.3); }
            
            /* ✅ Pagination Styles */
            .pagination-container { display: flex; justify-content: center; align-items: center; gap: 8px; padding: 20px 15px 80px 15px; }
            .page-btn { background: #1e293b; color: #cbd5e1; border: 1px solid #334155; padding: 10px 15px; border-radius: 10px; font-weight: 700; cursor: pointer; transition: 0.2s; font-size: 14px; }
            body.oled-mode .page-btn { background: #0a0a0a; border-color: #1a1a1a; }
            .page-btn:hover { background: #334155; color: white; }
            .page-btn.active { background: linear-gradient(45deg, #ef4444, #dc2626); color: white; border-color: #ef4444; box-shadow: 0 0 8px rgba(239, 68, 68, 0.3); }
            .page-btn:disabled { background: #1e293b; color: #475569; cursor: not-allowed; border-color: #1e293b; }

           /* নতুন মেটা রো (Year এবং Category এর জন্য) */
           .movie-meta-row {
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-top: 5px;
           }
         .year-badge {
          background-color: #22B8FF;
          color: #fff;
          padding: 3px 8px;
          border-radius: 4px;
          font-size: 11px;
          font-weight: 700;
         }
         /* 🎨 টাইটেলের নিচের ক্যাটাগরি-ট্যাগ — মুভি বক্সের সায়ান-অ্যাকসেন্ট কালার (সাদা/ধূসর নয়) */
         .cat-small-tag {
         background: rgba(34, 211, 238, 0.14);
         color: #67E8F9;
         border: 1px solid rgba(34, 211, 238, 0.3);
         padding: 2px 6px;
         border-radius: 4px;
         font-size: 10px;
         font-weight: 800;
         margin-left: 4px;
         display: inline-block;
         }

         /* ========================= */
         /* ✅ TRENDING SLIDER STYLES */
         /* ========================= */
         .trending-section-wrapper {
            background: rgba(30, 41, 59, 0.4);
            margin: 10px 15px 20px 15px;
            padding: 15px;
            border-radius: 16px;
            border: 1px solid #334155;
         }
         body.oled-mode .trending-section-wrapper { background: #0a0a0a; border-color: #1a1a1a; }

            .section-header {
            padding-bottom: 10px;
            font-size: 15px;
            font-weight: 800; 
            color: #fff; 
            display: flex; 
            align-items: center; 
            gap: 8px; 
            margin-bottom: 10px;
         }
         .section-header i { color: #ff4b2b; }

         .trending-slider-container {
            overflow-x: auto;
            display: flex;
            gap: 15px;
            scroll-behavior: smooth;
            padding-bottom: 5px;
            -ms-overflow-style: none;  
            scrollbar-width: none;  
         }
         .trending-slider-container::-webkit-scrollbar { display: none; }

         .trending-card { 
            flex: 0 0 auto;
            width: 240px; /* Wide Thumbnail Size */
            background: #0f172a;
            border-radius: 12px;
            overflow: hidden;
            box-shadow: 0 4px 10px rgba(0,0,0,0.5);
            border: 2px solid #334155;
            cursor: pointer;
            position: relative;
            transition: transform 0.2s;
         }
         body.oled-mode .trending-card { background: #000; border-color: #1a1a1a; }
         .trending-card:active { transform: scale(0.95); }

         .poster-slider { 
            width: 100%; 
            aspect-ratio: 16/9; 
            position: relative; 
         }
         .poster-slider img { 
            width: 100%; 
            height: 100%; 
            object-fit: cover; 
            display: block; 
         }

         .badge-18-slider { 
            position: absolute; 
            top: 5px; 
            left: 5px; 
            background: #ef4444; 
            color: white; 
            font-size: 9px; 
            font-weight: 800; 
            padding: 2px 6px; 
            border-radius: 4px; 
            z-index: 2; 
            box-shadow: 0 2px 4px rgba(0,0,0,0.5);
         }

         .rank-badge {
            position: absolute;
            top: 5px;
            right: 5px;
            background: rgba(0, 0, 0, 0.7);
            color: #fbbf24;
            width: 24px;
            height: 24px;
            border-radius: 50%;
            display: flex;
            align-items: center;
            justify-content: center;
            font-size: 12px;
            font-weight: 800;
            z-index: 2;
            border: 1px solid #fbbf24;
         }

         .info-slider { 
            padding: 8px; 
         }
         .movie-title-slider { 
            font-size: 12px; 
            color: #fff; 
            font-weight: 600; 
            white-space: nowrap; 
            overflow: hidden; 
            text-overflow: ellipsis; 
            margin-bottom: 2px;
         }
         .movie-meta-slider { 
            font-size: 10px; 
            color: #94a3b8; 
            display: flex; 
            justify-content: space-between;
         }

         /* 🔥 স্পন্সর অ্যাড কার্ড — ডাউনলোড বাটনের মত সাইজ/স্টাইল (হোম ফিড + ডাউনলোড পপ-আপ) */
         .sponsor-card {
            width: 100%;
            display: flex;
            align-items: center;
            gap: 12px;
            background: #0f172a;
            border: 1px solid #334155;
            border-radius: 10px;
            padding: 14px 15px;
            cursor: pointer;
            margin: 4px 0;
            transition: transform 0.15s, border-color 0.2s;
         }
         .sponsor-card:active { transform: scale(0.98); border-color: #fbbf24; }
         body.oled-mode .sponsor-card { background: #050505; border-color: #1a1a1a; }
         .sponsor-emoji { font-size: 24px; line-height: 1; }
         .sponsor-txt { flex: 1; text-align: left; min-width: 0; }
         .sponsor-title { color: #fbbf24; font-weight: 800; font-size: 14px; }
         .sponsor-sub { color: #94a3b8; font-size: 11px; margin-top: 3px; }
         .sponsor-tag {
            background: linear-gradient(135deg, #ff9966, #ff4b2b);
            color: #fff; font-weight: 700; font-size: 10px;
            padding: 4px 8px; border-radius: 6px; white-space: nowrap;
         }

            /* ═══════════════════════════════════════════════════════════
               🎨 THEME v4 — প্রিমিয়াম নেভি-ব্লু (মালিকের নতুন নির্দেশ:
               রেফারেন্স সাইটের মতো নরম ও হালকা — গাঢ় নেভি × সায়ান-ব্লু-পার্পল
               অ্যাকসেন্ট; চোখের উপর কম চাপ, দেখতে প্রিমিয়াম)
               সব আগের স্টাইল অক্ষত — শুধু রঙ আর নতুন কম্পোনেন্ট।
               ═══════════════════════════════════════════════════════════ */
            body { background: #060B16 !important; }
            #welcomeScreen { background: radial-gradient(circle at 50% 25%, #0F1E3C 0%, #081222 55%, #04070F 100%) !important; }
            .ws-brand { background: linear-gradient(90deg, #22D3EE, #818CF8, #EF4444, #F59E0B, #22D3EE) !important; background-size: 400% 100% !important; -webkit-background-clip: text !important; -webkit-text-fill-color: transparent !important; animation: wsColorShift 3.2s linear infinite, pulse 1.5s infinite !important; }
            @keyframes wsColorShift { 0% { background-position: 0% 50%; } 100% { background-position: 400% 50%; } }
            header { background: #060B16 !important; border-bottom: 1px solid #14203A !important; }  /* 🛠 সলিড ব্যাকগ্রাউন্ড — স্ক্রলে হেডিং কাটা পরিষ্কার দেখায় */
            body.oled-mode header { background: rgba(3, 5, 9, 0.96) !important; border-color: #101620 !important; }
            .logo { background: linear-gradient(45deg, #22D3EE, #818CF8) !important; -webkit-background-clip: text !important; -webkit-text-fill-color: transparent !important; }
            #topAdBar { background: rgba(6, 11, 22, 0.97) !important; border-color: #14203A !important; }
            body.oled-mode #topAdBar { background: rgba(3, 5, 9, 0.97) !important; border-color: #101620 !important; }
            .hdr-request-btn { position: absolute; right: 12px; top: 50%; transform: translateY(-50%); background: linear-gradient(135deg, #3B82F6, #8B5CF6); color: #fff; border: none; padding: 8px 15px; border-radius: 999px; font-weight: 800; font-size: 12px; cursor: pointer; display: flex; align-items: center; gap: 6px; box-shadow: 0 4px 14px rgba(99, 102, 241, 0.4); font-family: 'Inter', sans-serif; }
            /* 🎧 অ্যাডমিন-কন্টাক্ট বাটন (Request-এর পাশে) — ৪-অপশন সাপোর্ট-মেনু খোলে */
            .hdr-contact-btn { position: absolute; right: 182px; top: 50%; transform: translateY(-50%); background: rgba(139, 92, 246, 0.16); border: 1px solid rgba(168, 85, 247, 0.55); color: #C4B5FD; width: 33px; height: 33px; border-radius: 999px; font-size: 14px; cursor: pointer; display: flex; align-items: center; justify-content: center; }
            /* 💰 হেডারের কয়েন-ব্যাজ (মালিকের ৭ম রাউন্ড — Request-এর পাশে; ক্লিক করলে কয়েন-প্যানেল খুলবে) */
            .hdr-request-btn { position: absolute; right: 84px !important; }
            .hdr-coin-btn { position: absolute; right: 12px; top: 50%; transform: translateY(-50%); background: linear-gradient(135deg, #F59E0B, #D97706); border: 1px solid rgba(251, 191, 36, 0.65); color: #FFF8E1; padding: 8px 12px; border-radius: 999px; font-weight: 900; font-size: 12px; cursor: pointer; display: flex; align-items: center; gap: 5px; box-shadow: 0 4px 14px rgba(245, 158, 11, 0.4); font-family: 'Inter', sans-serif; }
            .hdr-coin-btn:active { transform: translateY(-50%) scale(0.94); }
            .hdr-coin-btn .coin-icn { font-size: 13px; }
            @media (max-width: 360px) { .hdr-contact-btn { right: 170px; } .hdr-request-btn { right: 80px !important; padding: 8px 10px !important; font-size: 11px !important; } .hdr-coin-btn { padding: 7px 9px; font-size: 11px; } }
            /* 💰 কয়েন-প্যানেল */
            .coin-bal-card { background: linear-gradient(135deg, rgba(245, 158, 11, 0.16), rgba(217, 119, 6, 0.07)); border: 1px solid rgba(251, 191, 36, 0.45); border-radius: 14px; padding: 14px 16px; display: flex; align-items: center; justify-content: space-between; margin-top: 12px; }
            .coin-bal-num { font-size: 24px; font-weight: 900; color: #FBBF24; }
            .coin-vip-chip { background: rgba(139, 92, 246, 0.18); border: 1px solid rgba(168, 85, 247, 0.5); color: #DDD6FE; font-size: 10.5px; font-weight: 800; padding: 4px 10px; border-radius: 999px; }
            .coin-row { background: rgba(15, 23, 42, 0.75); border: 1px solid #1D2C4A; border-radius: 14px; padding: 12px 14px; margin-top: 10px; display: flex; align-items: center; justify-content: space-between; gap: 10px; }
            .coin-row-title { font-size: 13px; font-weight: 900; color: #E2E8F0; }
            .coin-row-sub { font-size: 10.5px; color: #94A3B8; margin-top: 3px; line-height: 1.5; }
            .coin-bonus-btn { background: linear-gradient(135deg, #10B981, #059669); color: #fff; border: none; padding: 10px 16px; border-radius: 12px; font-weight: 900; font-size: 12px; cursor: pointer; white-space: nowrap; box-shadow: 0 4px 12px rgba(16, 185, 129, 0.35); font-family: 'Inter', sans-serif; }
            .coin-bonus-btn:disabled { background: #334155; color: #64748b; box-shadow: none; cursor: not-allowed; }
            .coin-cd-chip { background: rgba(139, 92, 246, 0.18); border: 1px solid rgba(168, 85, 247, 0.5); color: #C4B5FD; font-weight: 800; font-size: 12px; padding: 9px 14px; border-radius: 12px; white-space: nowrap; font-variant-numeric: tabular-nums; }
            .ref-link-row { display: flex; gap: 7px; margin-top: 9px; }
            .ref-link-inp { flex: 1; background: #0C1526; border: 1px solid rgba(139, 92, 246, 0.45); border-radius: 10px; color: #C4B5FD; font-size: 10.5px; padding: 9px 10px; font-family: 'Inter', sans-serif; overflow: hidden; text-overflow: ellipsis; }
            .ref-copy-btn { background: linear-gradient(135deg, #06B6D4, #0891B2); color: #fff; border: none; padding: 9px 14px; border-radius: 10px; font-weight: 900; font-size: 11px; cursor: pointer; font-family: 'Inter', sans-serif; }
            .vip-row { background: rgba(15, 23, 42, 0.75); border: 1px solid rgba(245, 158, 11, 0.35); border-radius: 12px; padding: 10px 13px; margin-top: 8px; display: flex; align-items: center; justify-content: space-between; }
            .vip-plan-name { font-size: 12.5px; font-weight: 900; color: #FBBF24; }
            .vip-plan-sub { font-size: 10px; color: #94A3B8; margin-top: 2px; }
            .vip-buy-btn { background: linear-gradient(135deg, #F59E0B, #D97706); color: #FFF8E1; border: none; padding: 9px 15px; border-radius: 10px; font-weight: 900; font-size: 12px; cursor: pointer; white-space: nowrap; font-family: 'Inter', sans-serif; }
            /* 👑 Active-চিপ (মালিকের ৯ম রাউন্ড): যে প্ল্যান ইউজার কিনেছে সেই বাটনের জায়গায় "Active" */
            .vip-active-chip { display: inline-block; background: linear-gradient(135deg, #10B981, #059669); color: #ECFDF5; padding: 9px 15px; border-radius: 10px; font-weight: 900; font-size: 12px; white-space: nowrap; box-shadow: 0 2px 10px rgba(16, 185, 129, 0.35); font-family: 'Inter', sans-serif; }
            /* 🎯 ফ্রি-VIP প্রগ্রেস-বার (আমাদের স্টাইল — সবুজ-এমারল্ড) */
            .freevip-prog { background: rgba(16, 185, 129, 0.18); color: #6EE7B7; font-size: 10px; font-weight: 900; padding: 3px 9px; border-radius: 999px; white-space: nowrap; }
            .freevip-bar { height: 8px; background: rgba(148, 163, 184, 0.18); border-radius: 999px; margin: 9px 0 7px 0; overflow: hidden; }
            .freevip-fill { height: 100%; background: linear-gradient(90deg, #10B981, #34D399); border-radius: 999px; transition: width 0.4s ease; }
            /* 🎁 মিষ্টি-গিফট-বক্স: হোম-ব্যানার + মোডাল + লাইভ-টিকার (আমাদের স্টাইল — ইন্ডিগো-ভায়োলেট) */
            #giftBanner { display: none; margin: 0 0 10px 0; border-radius: 14px; padding: 12px 14px; background: linear-gradient(135deg, rgba(139, 92, 246, 0.22), rgba(59, 130, 246, 0.10)); border: 1px solid rgba(168, 85, 247, 0.55); align-items: center; justify-content: space-between; gap: 10px; cursor: pointer; }
            #giftBanner .gb-title { font-size: 13px; font-weight: 900; color: #E9D5FF; }
            #giftBanner .gb-sub { font-size: 10.5px; color: #A5B4FC; margin-top: 3px; }
            .gb-open-btn { background: linear-gradient(135deg, #8B5CF6, #D946EF); color: #fff; border: none; padding: 10px 16px; border-radius: 12px; font-weight: 900; font-size: 12px; cursor: pointer; white-space: nowrap; box-shadow: 0 4px 14px rgba(168, 85, 247, 0.4); font-family: 'Inter', sans-serif; }
            .gift-boxes { display: flex; gap: 10px; margin-top: 14px; }
            .gift-box { flex: 1; background: rgba(15, 23, 42, 0.8); border: 1.5px solid #1D2C4A; border-radius: 14px; padding: 18px 6px 14px; text-align: center; cursor: pointer; transition: transform 0.15s, border-color 0.2s; }
            .gift-box:active { transform: scale(0.95); }
            .gift-box .gbx-icn { font-size: 30px; }
            .gift-box .gbx-label { font-size: 11px; font-weight: 800; color: #94A3B8; margin-top: 8px; }
            .gift-box.opened { cursor: default; background: rgba(30, 41, 59, 0.6); }
            .gift-box .gbx-val { font-size: 15px; font-weight: 900; color: #FBBF24; margin-top: 8px; }
            .gift-box.picked { border-color: #FBBF24 !important; background: rgba(245, 158, 11, 0.12) !important; box-shadow: 0 0 16px rgba(245, 158, 11, 0.3); }
            .gift-box.picked .gbx-mine { color: #FBBF24; font-size: 9.5px; font-weight: 900; margin-top: 3px; }
            #giftTicker { position: fixed; bottom: 68px; left: 10px; max-width: calc(100% - 20px); z-index: 900; background: rgba(12, 21, 38, 0.94); border: 1px solid rgba(245, 158, 11, 0.55); color: #FDE68A; font-size: 11px; font-weight: 800; padding: 8px 13px; border-radius: 999px; display: none; box-shadow: 0 6px 18px rgba(0, 0, 0, 0.45); cursor: pointer; }
            .hdr-contact-btn:active { transform: translateY(-50%) scale(0.9); }
            .contact-opt { display: flex; align-items: center; gap: 10px; width: 100%; background: rgba(139, 92, 246, 0.12); border: 1px solid rgba(168, 85, 247, 0.45); color: #E9D5FF; font-weight: 800; font-size: 13px; padding: 12px 14px; border-radius: 12px; cursor: pointer; margin-top: 8px; font-family: 'Inter', sans-serif; text-align: left; }
            .contact-opt:active { transform: scale(0.97); }
            .contact-user { text-align: center; color: #A78BFA; font-size: 11px; font-weight: 700; margin-top: 12px; }
            .hdr-request-btn:active { transform: translateY(-50%) scale(0.94); }
            .cat-chip { background: #0C1526 !important; border: 1px solid #1D2C4A !important; color: #A9B7D6 !important; }
            .cat-chip.active { background: linear-gradient(135deg, #22D3EE, #6366F1) !important; border-color: transparent !important; box-shadow: 0 4px 14px rgba(34, 211, 238, 0.3) !important; color: #fff !important; }
            .movie-card { background: #0A1220 !important; }
            body.oled-mode .movie-card { background: #030509 !important; }
            .movie-card::before { background: linear-gradient(135deg, #22D3EE, #3B82F6, #8B5CF6) !important; }
            .movie-info { background: rgba(8, 14, 28, 0.82) !important; }
            .movie-cat-tag { background: rgba(34, 211, 238, 0.85) !important; color: #04202B !important; }
            .nav-item.active { color: #22D3EE !important; }
            .bottom-nav { background: rgba(6, 11, 22, 0.96) !important; border-top: 1px solid #14203A !important; }
            body.oled-mode .bottom-nav { background: rgba(3, 5, 9, 0.96) !important; border-color: #101620 !important; }
            .modal-content { background: #0C1526 !important; border: 1px solid #1D2C4A; }
            body.oled-mode .modal-content { background: #030509 !important; }
            .search-input { background: #0C1526 !important; border-color: rgba(167, 139, 250, 0.35) !important; }  /* 🛠 ল্যাভেন্ডার বর্ডার — বক্সটা আলাদা করে বোঝা যায় */
            body.oled-mode .search-input { background: #030509 !important; }
            .sending-open-btn { background: linear-gradient(45deg, #3B82F6, #8B5CF6) !important; }
            .suggest-box { background: #0C1526 !important; border-color: #1D2C4A !important; }
            .page-btn { background: #0C1526 !important; border-color: #1D2C4A !important; }
            .page-btn.active { background: linear-gradient(135deg, #22D3EE, #6366F1) !important; border-color: transparent !important; box-shadow: 0 0 10px rgba(34, 211, 238, 0.3) !important; }

            /* 🏷️ কার্ড ব্যাজ-সেট: ভাষা ব্যাজ + কোয়ালিটি পিল + টাইম (কার্ড পরিষ্কার — ভিউ/ফাইল/সাল/ক্রাউন ব্যাজ সরানো) */
            .lang-badge { position: absolute; top: 8px; left: 8px; background: rgba(4, 9, 18, 0.85); border: 1px solid rgba(56, 189, 248, 0.5); color: #7DD3FC; font-size: 9px; font-weight: 800; padding: 3px 7px; border-radius: 6px; z-index: 7; box-shadow: 0 2px 8px rgba(0, 0, 0, 0.5); letter-spacing: 0.3px; max-width: 70%; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
            /* 🏷️ ক্যাটাগরি-ট্যাগ — মালিকের স্পেক: স্বচ্ছ ডার্ক ব্যাকগ্রাউন্ড + ল্যাভেন্ডার বর্ডার + অফ-হোয়াইট লেখা
               (পরিষ্কার ও প্রিমিয়াম লুক); 🔞 18+ ট্যাগ আগের মতোই লাল — সতর্কতা-পরিচয় থাকবে */
            .poster-cats { position: absolute; top: 6px; left: 6px; max-width: 80%; display: flex; flex-direction: row; flex-wrap: wrap; align-items: flex-start; gap: 3px; z-index: 6; }
            .poster-cat { background: rgba(10, 14, 30, 0.68); border: 1px solid rgba(196, 181, 253, 0.62); color: #F1EFFB; font-size: 8px; font-weight: 800; letter-spacing: 0.2px; padding: 2.5px 7px; border-radius: 999px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; max-width: 100%; backdrop-filter: blur(4px); box-shadow: 0 2px 6px rgba(0, 0, 0, 0.4); }
            .poster-cat.adult { background: rgba(60, 8, 8, 0.75); border-color: rgba(239, 68, 68, 0.7); color: #FCA5A5; }  /* 🔞 18+ = লাল ট্যাগ */
            .poster-cats .mini-new { position: static !important; }
            .quality-pills { position: absolute; bottom: 8px; right: 8px; background: linear-gradient(90deg, rgba(7, 15, 30, 0.92), rgba(30, 58, 138, 0.9)); border: 1px solid rgba(56, 189, 248, 0.45); color: #BFDBFE; font-size: 9px; font-weight: 800; padding: 3px 7px; border-radius: 6px; z-index: 7; display: flex; align-items: center; gap: 4px; max-width: 75%; white-space: nowrap; }
            .movie-card .fav-btn { left: auto; right: 8px; top: 8px; }
            .time-ago { color: #8a8a94; font-size: 11px; font-weight: 600; }
            .sec-head-flex { display: flex; align-items: center; justify-content: space-between; gap: 8px; }
            .see-all-btn { background: rgba(34, 211, 238, 0.12); border: 1px solid rgba(34, 211, 238, 0.4); color: #67E8F9; font-size: 11px; font-weight: 800; padding: 4px 11px; border-radius: 999px; cursor: pointer; white-space: nowrap; font-family: 'Inter', sans-serif; }
            /* 🆕 আজকের আপলোড কাউন্ট-ব্যাজ (আপকামিং ক্যাটালগের কাউন্ট-চিপের মতোই ছোট সুন্দর পিল) */
            .today-count-badge { background: rgba(34, 211, 238, 0.14); border: 1px solid rgba(34, 211, 238, 0.45); color: #67E8F9; border-radius: 999px; padding: 2px 10px; font-size: 11px; font-weight: 800; white-space: nowrap; font-family: 'Inter', sans-serif; margin-left: 2px; box-shadow: 0 2px 8px rgba(34, 211, 238, 0.15); }
            .see-all-btn:active { transform: scale(0.94); }
            .clear-btn { background: rgba(244, 63, 94, 0.1); border-color: rgba(244, 63, 94, 0.4); color: #fb7185; }

            /* 📌 পিন করা মুভি স্লাইডার (সর্বোচ্চ ৫টা — অ্যাডমিন প্যানেল থেকে পিন হয়) —
               অটো-স্লাইড + ‹ › অ্যারো + ডট নেভিগেশন; আঙুল টেনেও স্লাইড; পুরো কার্ডে ক্লিক → মুভি পেজ */
            .spotlight-wrap { margin: 6px 12px 14px; background: linear-gradient(135deg, rgba(15, 30, 58, 0.75), rgba(6, 10, 20, 0.94)); border: 1px solid #1D2C4A; border-radius: 20px; padding: 12px; }
            body.oled-mode .spotlight-wrap { background: #030509; border-color: #101620; }
            #spotlightSlider { display: flex; gap: 10px; overflow-x: auto; scroll-snap-type: x mandatory; scrollbar-width: none; -webkit-overflow-scrolling: touch; border-radius: 16px; }
            #spotlightSlider::-webkit-scrollbar { display: none; }
            .spot-card { position: relative; flex: 0 0 100%; min-width: 100%; height: 230px; border-radius: 16px; overflow: hidden; background: #0A1220; scroll-snap-align: start; cursor: pointer; box-shadow: 0 8px 20px rgba(0, 0, 0, 0.55); }
            /* 🛠 পিন-স্লাইডার: mandatory snap — হাতে টানা অর্ধেকে থামলেও কার্ড ঠিক জায়গায় বসবে
               (আগে মাঝ-পথে আটকে আগের কার্ডের সরু অংশ উঁকি দিচ্ছিল) */
            .spot-scroll { display: flex; overflow-x: auto; scroll-snap-type: x mandatory; scrollbar-width: none; -webkit-overflow-scrolling: touch; }
            .spot-scroll::-webkit-scrollbar { display: none; }
            .spot-arrow { position: absolute; top: 50%; margin-top: -18px; width: 36px; height: 36px; border-radius: 50%; background: rgba(0, 0, 0, 0.6); border: 1px solid rgba(196, 181, 253, 0.35); color: #FFFFFF; font-size: 17px; font-weight: 900; cursor: pointer; z-index: 20; display: flex; align-items: center; justify-content: center; backdrop-filter: blur(4px); transition: 0.2s; padding: 0; line-height: 1; }  /* 🛠 মালিকের স্পেক: ছবিতে আর মিশে না যায় */
            .spot-arrow:active { transform: scale(0.9); background: rgba(34, 211, 238, 0.35); color: #fff; }
            .spot-arrow.prev { left: 10px; }
            .spot-arrow.next { right: 10px; }
            .spot-dots { display: flex; gap: 6px; justify-content: center; margin-top: 10px; }
            .spot-dot { width: 7px; height: 7px; border-radius: 99px; background: #24355C; border: none; cursor: pointer; padding: 0; transition: 0.25s; }
            .spot-dot.on { background: #22D3EE; width: 22px; box-shadow: 0 0 8px rgba(34, 211, 238, 0.6); }
            .spot-card img { width: 100%; height: 100%; object-fit: cover; display: block; pointer-events: none; }
            .spot-shade { position: absolute; inset: 0; background: linear-gradient(to top, rgba(0, 0, 0, 0.95) 0%, rgba(0, 0, 0, 0.35) 45%, transparent 78%); }
            .spot-badge { position: absolute; top: 10px; left: 10px; background: linear-gradient(90deg, #f59e0b, #ef4444); color: #fff; font-size: 10px; font-weight: 900; padding: 5px 11px; border-radius: 999px; letter-spacing: 0.6px; box-shadow: 0 4px 14px rgba(245, 158, 11, 0.5); }
            .spot-info { position: absolute; bottom: 12px; left: 12px; right: 12px; }
            .spot-title { font-size: 16px; font-weight: 900; color: #fff; line-height: 1.3; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; text-shadow: 0 2px 8px rgba(0, 0, 0, 0.8); }
            .spot-meta { font-size: 11px; color: #b9b9c4; margin-top: 4px; font-weight: 700; }
            .spot-watch { margin-top: 10px; background: linear-gradient(90deg, #3B82F6, #8B5CF6); color: #fff; padding: 9px 18px; border-radius: 999px; font-weight: 900; font-size: 13px; box-shadow: 0 6px 18px rgba(99, 102, 241, 0.45); display: inline-flex; gap: 7px; align-items: center; font-family: 'Inter', sans-serif; }
            .spot-card:active .spot-watch { transform: scale(0.96); }

            /* 🆕 মিনি ল্যান্ডস্কেপ কার্ড (২৪ ঘণ্টা টপ / আজকের আপলোড — Recently Added-র মতো ১৬:৯ থাম্বনেইল) */
            .mini-card { min-width: 204px; max-width: 204px; border-radius: 14px; overflow: hidden; background: #0A1220; border: 1px solid #1D2C4A; flex-shrink: 0; position: relative; cursor: pointer; scroll-snap-align: start; box-shadow: 0 6px 16px rgba(0, 0, 0, 0.5); transition: transform 0.15s, border-color 0.15s; }
            /* 🆕 ১৮শ রাউন্ড: ট্রেন্ডিং-কার্ডের কোয়ালিটি/EP পিল — হোম-কার্ডের quality-pills-এর ছোট সংস্করণ */
            .mini-pills { display: flex; align-items: center; gap: 4px; margin: 4px 8px 0; font-size: 10.5px; font-weight: 800; color: #7DD3FC; background: rgba(14,165,233,.12); border: 1px solid rgba(14,165,233,.35); border-radius: 8px; padding: 4px 7px; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
            .mini-pills i { font-size: 9px; }
            body.oled-mode .mini-card { background: #030509; border-color: #101620; }
            .mini-card:active { transform: scale(0.96); border-color: #22D3EE; }
            .mini-card img { width: 100%; aspect-ratio: 16/9; object-fit: cover; display: block; background: #0A1220; }
            .mini-rank { position: absolute; bottom: 6px; right: 6px; min-width: 19px; height: 17px; border-radius: 6px; background: linear-gradient(135deg, #fbbf24, #ef4444); color: #1c0606; font-size: 9px; font-weight: 900; display: flex; align-items: center; justify-content: center; padding: 0 4px; z-index: 6; }
            .mini-new { position: absolute; top: 6px; left: 6px; background: linear-gradient(135deg, #f59e0b, #ef4444); color: #fff; font-size: 8px; font-weight: 900; padding: 2.5px 7px; border-radius: 6px; z-index: 6; }
            .mini-18 { position: absolute; top: 6px; right: 6px; background: #ef4444; color: #fff; font-size: 8px; font-weight: 900; padding: 2.5px 7px; border-radius: 6px; z-index: 6; }
            .mini-title { padding: 7px 8px 1px; font-size: 12px; font-weight: 800; color: #fff; line-height: 1.3; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; min-height: 46px; }  /* 🛠 ২-লাইন টাইটেল-বক্স — ১-লাইন ও ২-লাইন কার্ডে মেটা-গ্যাপ একই থাকবে */
            .mini-meta { padding: 1px 8px 8px; font-size: 10px; color: #8FA3C8; font-weight: 700; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }

            /* 📅 আসন্ন মুভি ব্যানার + ক্যাটালগ মোডাল */
            .upc-banner { margin: 2px 12px 12px; display: none; align-items: center; justify-content: space-between; gap: 8px; background: linear-gradient(135deg, rgba(15, 30, 58, 0.55), rgba(6, 10, 20, 0.94)); border: 1px solid rgba(34, 211, 238, 0.4); border-radius: 14px; padding: 11px 12px; cursor: pointer; }
            .upc-banner.show { display: flex; }
            body.oled-mode .upc-banner { background: #030509; border-color: rgba(34, 211, 238, 0.3); }
            .upc-banner-txt { font-size: 12.5px; font-weight: 700; color: #A5D8FF; flex: 1; line-height: 1.4; }
            .upc-alert-btn { background: linear-gradient(90deg, #22D3EE, #0EA5E9); color: #062A36; border: none; font-weight: 900; font-size: 11.5px; padding: 8px 15px; border-radius: 999px; cursor: pointer; white-space: nowrap; font-family: 'Inter', sans-serif; }
            .upc-alert-btn:active { transform: scale(0.95); }
            .upc-note { background: rgba(34, 211, 238, 0.08); border: 1px solid rgba(34, 211, 238, 0.3); color: #A5F3FC; font-size: 11.5px; padding: 9px 12px; border-radius: 10px; line-height: 1.6; margin-bottom: 12px; }
            .upc-chips { display: flex; gap: 7px; overflow-x: auto; padding-bottom: 8px; margin-bottom: 6px; }
            .upc-chip { background: #0C1526; border: 1px solid #1D2C4A; color: #A9B7D6; font-size: 11.5px; font-weight: 800; padding: 7px 14px; border-radius: 999px; cursor: pointer; white-space: nowrap; flex-shrink: 0; font-family: 'Inter', sans-serif; }
            .upc-chip.active { background: linear-gradient(135deg, #22D3EE, #6366F1); color: #fff; border-color: transparent; }
            .upc-grid { display: grid; grid-template-columns: 1fr 1fr 1fr; gap: 9px; }
            .upc-card { background: rgba(10, 18, 32, 0.95); border: 1px solid #1D2C4A; border-radius: 12px; overflow: hidden; }
            body.oled-mode .upc-card { background: #030509; border-color: #101620; }
            .upc-card-img { position: relative; aspect-ratio: 2/3; background: #0A1220; }
            .upc-card-img img { width: 100%; height: 100%; object-fit: cover; display: block; }
            .upc-lang { position: absolute; top: 4px; left: 4px; background: rgba(4, 9, 18, 0.85); border: 1px solid rgba(56, 189, 248, 0.45); color: #7DD3FC; font-size: 7px; font-weight: 800; padding: 1.5px 4px; border-radius: 4px; white-space: nowrap; }
            .upc-date { position: absolute; bottom: 4px; left: 4px; background: rgba(34, 211, 238, 0.92); color: #05252F; font-size: 7.5px; font-weight: 900; padding: 1.5px 4.5px; border-radius: 4px; }
            .upc-body { padding: 7px 8px 9px; }
            .upc-title { font-size: 11px; font-weight: 800; color: #fff; line-height: 1.3; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; min-height: 29px; }
            .upc-count { font-size: 9.5px; color: #fb7185; font-weight: 800; margin-top: 3px; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
            .upc-alert { width: 100%; margin-top: 7px; background: linear-gradient(90deg, #22D3EE, #0EA5E9); border: none; color: #062A36; font-weight: 900; font-size: 9.5px; padding: 7px 4px; border-radius: 8px; cursor: pointer; font-family: 'Inter', sans-serif; }
            .upc-alert.on { background: linear-gradient(90deg, #059669, #10b981); color: #fff; }

            /* 🔎 লাইভ সার্চ সাজেশন ড্রপডাউন */
            .suggest-box { display: none; margin: 0 15px 8px; background: #0e0e12; border: 1px solid #2b2b33; border-radius: 14px; overflow: hidden; box-shadow: 0 12px 30px rgba(0, 0, 0, 0.7); max-height: 340px; overflow-y: auto; }
            body.oled-mode .suggest-box { background: #050505; border-color: #1a1a1a; }
            .sug-item { display: flex; align-items: center; gap: 10px; padding: 8px 10px; cursor: pointer; border-bottom: 1px solid #1c1c21; }
            .sug-item:last-child { border-bottom: none; }
            .sug-item:active { background: #1a1a20; }
            .sug-item img { width: 42px; height: 58px; object-fit: cover; border-radius: 8px; flex-shrink: 0; background: #0b0b0f; }
            .sug-txt { flex: 1; min-width: 0; }
            .sug-title { font-size: 12.5px; font-weight: 700; color: #fff; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
            .sug-meta { font-size: 10.5px; color: #8a8a94; margin-top: 2px; font-weight: 600; }
            .sug-play { color: #fbbf24; font-size: 12px; }

            /* 🕒 হিস্ট্রি কার্ড (হোম-স্ট্রিপ + হিস্ট্রি ট্যাব) */
            .hist-card { min-width: 250px; max-width: 250px; scroll-snap-align: start; background: rgba(12, 12, 16, 0.92); border: 1px solid #2b2b33; border-radius: 14px; overflow: hidden; position: relative; cursor: pointer; flex-shrink: 0; transition: opacity 0.3s, transform 0.3s; }
            body.oled-mode .hist-card { background: #050505; border-color: #1a1a1a; }
            .hist-card:active { transform: scale(0.97); }
            .hist-badge { position: absolute; top: 8px; left: 8px; background: linear-gradient(90deg, #f59e0b, #ef4444); color: #fff; font-size: 9px; font-weight: 900; padding: 4px 10px; border-radius: 999px; display: flex; gap: 4px; align-items: center; z-index: 6; }
            .hist-card img { width: 100%; aspect-ratio: 16/9; object-fit: cover; display: block; }
            .hist-body { padding: 8px 10px 10px; }
            .hist-title { font-size: 12px; font-weight: 800; color: #fff; line-height: 1.35; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
            .hist-meta { font-size: 10px; color: #8a8a94; margin-top: 4px; display: flex; justify-content: space-between; align-items: center; font-weight: 600; }
            .hist-watch { color: #fbbf24; font-weight: 800; }

            /* 📩 রিকোয়েস্ট মোডাল */
            .req-input { width: 100%; background: #0b0b0f; border: 1.5px solid #2b2b33; color: #fff; padding: 13px 14px; border-radius: 12px; font-size: 14px; font-weight: 600; margin: 12px 0; font-family: 'Inter', sans-serif; outline: none; }
            .req-input:focus { border-color: #f59e0b; box-shadow: 0 0 0 3px rgba(245, 158, 11, 0.15); }
            .req-send { width: 100%; background: linear-gradient(90deg, #f59e0b, #ef4444); border: none; color: #fff; font-weight: 900; font-size: 14px; padding: 13px; border-radius: 12px; cursor: pointer; font-family: 'Inter', sans-serif; }
            .req-send:active { transform: scale(0.97); }

            /* ═════════════════════════════════════════════════════════════
               🎨 THEME v6 — PREMIUM FLAT "MIDNIGHT VIOLET" (মালিকের নতুন নির্দেশ):
               1) ফ্রেন্ড-স্টাইলের মতো ফ্ল্যাট ডিজাইন — কোনো বক্স-লেআউটের ভিতরে কিছু রাখা হয় না
                  (স্পটলাইট / ২৪ ঘণ্টা / আজকের আপলোড / হোম-ফিড সব ফ্ল্যাট)
               2) ভায়োলেট-ইন্ডিগো প্রাইমারি অ্যাকসেন্ট + নরম ডার্ক নেভি — চোখে আরাম, দেখতে প্রিমিয়াম
               3) ক্যাটাগরি চিপে প্রতিটার আলাদা জোজলবি রং — মানুষের চোখে সরাসরি পড়ে
               4) হোম-ফিড কার্ড আরও ছোট-গোছানো: পোস্টার + নিচে প্লেইন টাইটেল (বক্স নেই)
               ═════════════════════════════════════════════════════════════ */

            /* 1) হেডার লোগো + রিকোয়েস্ট বাটন + ওয়েলকাম স্ক্রিন */
            .logo { background: linear-gradient(45deg, #A78BFA, #818CF8, #67E8F9) !important; -webkit-background-clip: text !important; }
            .hdr-request-btn { background: linear-gradient(135deg, #8B5CF6, #D946EF) !important; box-shadow: 0 4px 14px rgba(139, 92, 246, 0.45) !important; }
            .ws-brand { background: linear-gradient(45deg, #A78BFA, #818CF8, #22D3EE) !important; -webkit-background-clip: text !important; }
            .sending-open-btn { background: linear-gradient(45deg, #8B5CF6, #D946EF) !important; }

            /* 2) ক্যাটাগরি চিপস — এক লাইনে হরাইজন্টাল স্ক্রল + প্রতিটার নিজস্ব রং (--c1/--c2 inline দেওয়া) */
            /* 🧩 ক্যাটাগরি চিপ — ফ্রেন্ড-স্টাইল মাল্টি-রো র‍্যাপ (এক লাইন স্ক্রল আর নয়);
               বাটনগুলো ছোট সাইজে বসে — সবগুলো একসাথে চোখে পড়ে */
            .cat-row { flex-wrap: wrap !important; overflow: visible !important; padding: 12px 15px 6px 15px; }
            /* 🎛 ক্যাট-চিপ — ইউনিফর্ম ভায়োলেট-নীল থিম (মালিকের স্পেক): সব বাটনে একই বর্ডার/লেখা,
               শুধু সিলেক্টেড-এ গ্রেডিয়েন্ট; ফন্ট ১৩px + Title Case (uppercase তুলে দেওয়া হয়েছে) */
            .cat-chip { flex-shrink: 0; scroll-snap-align: start; padding: 8px 16px; font-weight: 700; font-size: 13px !important; background: rgba(148, 163, 184, 0.07) !important; border: 1px solid rgba(167, 139, 250, 0.4) !important; color: #E2E8F0 !important; }
            .cat-chip.active { background: linear-gradient(135deg, #8B5CF6, #6366F1) !important; border-color: transparent !important; color: #fff !important; box-shadow: 0 4px 16px rgba(139, 92, 246, 0.35) !important; }
            /* 🔞 18+ চিপ — লাল পরিচয় থাকবে, লেখা এখন পড়ার মতো উজ্জ্বল (মালিকের স্পেক: #FCA5A5) */
            .cat-chip-adult { background: rgba(127, 29, 29, 0.4) !important; border: 1px solid rgba(239, 68, 68, 0.75) !important; color: #FCA5A5 !important; font-weight: 800; }
            .cat-chip-adult.active { background: linear-gradient(135deg, #EF4444, #B91C1C) !important; color: #fff !important; }

            /* 3) হোম-ফিড কার্ড — ফ্রেন্ড-স্টাইল ফ্ল্যাট: গ্রেডিয়েন্ট বর্ডার-বক্স + ইনফো-বক্স সরানো;
               টাইটেল পোস্টারের নিচে প্লেইন বোল্ড — সাথে সাথেই চোখে পড়ে */
            .movie-card { background: transparent !important; border-radius: 14px; }
            body.oled-mode .movie-card { background: transparent !important; }
            .movie-card::before { display: none !important; }
            .movie-card img { border-radius: 12px; }
            .movie-info { background: transparent !important; border-top: none !important; padding: 9px 4px 2px !important; }
            body.oled-mode .movie-info { background: transparent !important; }
            .movie-list { gap: 16px !important; }  /* 🛠 কার্ডের মাঝে ১৬px — আরেকটু স্পষ্ট বিরতি */
            .movie-title { font-size: 14px !important; font-weight: 800 !important; letter-spacing: 0.2px; color: #F8FAFC !important; }
            .time-ago { color: #A5B4FC !important; font-size: 12.5px !important; font-weight: 600; }  /* 🛠 মালিকের স্পেক: সেকেন্ডারি লেখা #A5B4FC + ১২-১৩px */
            .movie-cat-tag { background: rgba(148, 163, 184, 0.16) !important; color: #CBD5E1 !important; }
            .lang-badge { background: rgba(3, 10, 22, 0.94) !important; color: #FFFFFF !important; border: 1px solid rgba(34, 211, 238, 0.55) !important; font-size: 10px !important; padding: 4px 8px !important; backdrop-filter: blur(6px); }
            .quality-pills { background: rgba(0, 0, 0, 0.75) !important; color: #FFFFFF !important; border: 1px solid rgba(148, 163, 184, 0.5) !important; font-size: 8.5px !important; padding: 2.5px 6px !important; max-width: 62% !important; backdrop-filter: blur(6px); bottom: 6px; right: 6px; }  /* 🛠 সামান্য ছোট + কোণায় — পোস্টারের টাইটেল আর ঢাকে না */

            /* 4) স্পটলাইট (পিন করা মুভি) — বক্স-লেআউট সরানো; ফ্রেন্ড-স্টাইল: পোস্টারের নিচে
               টাইটেল + ছোট কমপ্যাক্ট "Watch" পিল + মেটা; অটো-স্লাইড + ‹› + ডট অক্ষত */
            .spotlight-wrap { margin: 4px 12px 14px; background: transparent !important; border: none !important; padding: 0 !important; }
            body.oled-mode .spotlight-wrap { background: transparent !important; }
            .spot-card { position: relative; flex: 0 0 100%; min-width: 100%; height: auto !important; background: transparent !important; box-shadow: none !important; overflow: visible !important; border-radius: 0; scroll-snap-align: start; cursor: pointer; }
            .spot-imgwrap { position: relative; border-radius: 14px; overflow: hidden; aspect-ratio: 2/1; background: #0A1220; }
            body.oled-mode .spot-imgwrap { background: #030509; }
            .spot-imgwrap img { width: 100%; height: 100%; object-fit: cover; display: block; pointer-events: none; }
            .spot-below { padding: 9px 4px 0; }
            .spot-titlerow { display: flex; align-items: center; justify-content: space-between; gap: 10px; }
            .spot-title { font-size: 14.5px !important; font-weight: 800 !important; color: #F8FAFC !important; line-height: 1.35; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; text-shadow: none !important; display: block !important; min-width: 0; }  /* 🛠 min-width:0 — লম্বা টাইটেলেও Watch বাটন কার্ডের ভিতরে থাকবে */
            .spot-watch { margin-top: 0 !important; background: linear-gradient(135deg, #8B5CF6, #D946EF) !important; color: #fff; padding: 8px 16px !important; border-radius: 999px; font-weight: 800; font-size: 12.5px !important; box-shadow: 0 5px 14px rgba(139, 92, 246, 0.42) !important; display: inline-flex; gap: 6px; align-items: center; flex-shrink: 0; font-family: 'Inter', sans-serif; }
            .spot-card:active .spot-watch { transform: scale(0.95); }
            .spot-meta { font-size: 11px; color: #93A5C8 !important; margin-top: 4px; font-weight: 700; }
            .spot-arrow { top: 36%; }
            .spot-badge { background: linear-gradient(90deg, #F59E0B, #F97316) !important; box-shadow: 0 4px 14px rgba(245, 158, 11, 0.45) !important; }
            .spot-dot.on { background: #A78BFA !important; box-shadow: 0 0 8px rgba(167, 139, 250, 0.65) !important; }

            /* 5) ২৪ ঘণ্টা টপ ট্রেন্ডিং + আজকের আপলোড — বক্স-লেআউট সরানো (ফ্রেন্ড-স্টাইল সেকশন);
               ট্রেন্ডিং হেডার গোল্ড-অ্যাম্বার (চোখে পড়ে), মিনি-কার্ড ফ্ল্যাট */
            .trending-section-wrapper { background: transparent !important; border: none !important; padding: 0 !important; margin: 2px 12px 16px; }
            body.oled-mode .trending-section-wrapper { background: transparent !important; border-color: transparent !important; }
            .trending-section-wrapper .section-header { color: #FBD38D !important; }
            .trending-section-wrapper .section-header i { color: #F59E0B !important; }
            #todaySectionWrap .section-header { color: #fff !important; }
            #todaySectionWrap .section-header i { color: #22D3EE !important; }
            /* 🛠 সব-দেখুন বাটন — সব সেকশনে একই ধাঁচ (bordered pill); রং সেকশন-অনুযায়ী */
            .trending-section-wrapper .see-all-btn { background: rgba(251, 191, 36, 0.10) !important; border: 1px solid rgba(251, 191, 36, 0.45) !important; padding: 4px 11px !important; border-radius: 999px !important; }
            #todaySectionWrap .see-all-btn { color: #67E8F9 !important; background: rgba(34, 211, 238, 0.10) !important; border: 1px solid rgba(34, 211, 238, 0.45) !important; padding: 4px 11px !important; border-radius: 999px !important; }
            .mini-card { background: transparent !important; border: none !important; box-shadow: none !important; overflow: visible !important; }
            body.oled-mode .mini-card { background: transparent !important; }
            .mini-card img { border-radius: 12px; }
            .mini-title { padding: 7px 3px 2px !important; font-size: 12px !important; color: #F8FAFC; }
            .mini-meta { padding: 4px 3px 2px !important; font-size: 12px !important; color: #A5B4FC !important; }  /* 🛠 মালিকের স্পেক: সেকেন্ডারি লেখা #A5B4FC, মিনিমাম ১২px + টাইটেল থেকে নিচে গ্যাপ */
            /* 🆕 NEW ব্যাজ — সায়ান বর্ডার + গ্লো (মালিকের স্পেক: পরিষ্কার ও প্রিমিয়াম লুক) */
            .mini-new { background: rgba(3, 12, 24, 0.88) !important; border: 1.5px solid #22D3EE !important; color: #67E8F9 !important; box-shadow: 0 0 10px rgba(34, 211, 238, 0.55), inset 0 0 4px rgba(34, 211, 238, 0.18) !important; text-shadow: 0 0 6px rgba(34, 211, 238, 0.55); }
            /* 🛠 র‍্যাঙ্ক-ব্যাজ এখন NEW-এর নিচে বাঁ-কোণে — পাশের কার্ড উঁকি দিলেও ব্যাজ দেখা যাবে (আগে ডানে কেটে যেত) */
            .mini-rank { background: rgba(3, 10, 22, 0.9) !important; border: 1px solid rgba(251, 191, 36, 0.5) !important; color: #FBBF24 !important; top: 30px !important; left: 6px !important; right: auto !important; bottom: auto !important; }

            /* 6) সেকশন হেডার / নেভ / পেজিনেশন — ভায়োলেট অ্যাকসেন্ট */
            .section-header i { color: #A78BFA !important; }
            .nav-item.active { color: #A78BFA !important; }
            .page-btn.active { background: linear-gradient(135deg, #8B5CF6, #6366F1) !important; border-color: transparent !important; box-shadow: 0 0 10px rgba(139, 92, 246, 0.4) !important; }
            .see-all-btn { background: rgba(139, 92, 246, 0.12) !important; border: 1px solid rgba(167, 139, 250, 0.4) !important; color: #C4B5FD !important; }
            .fav-btn.active { color: #EF4444 !important; text-shadow: 0 0 10px rgba(239, 68, 68, 0.65); }  /* ❤️ সেভ করলেই হার্ট লাল (মালিকের নির্দেশ) */

            /* 7) হিস্ট্রি কার্ড রিকালার */
            .hist-card { background: #0A1220 !important; border-color: #1D2C4A !important; }
            body.oled-mode .hist-card { background: #030509 !important; border-color: #101620 !important; }
            .hist-badge { background: linear-gradient(90deg, #8B5CF6, #D946EF) !important; }
            .hist-watch { color: #C4B5FD !important; }

            /* 8) রিকোয়েস্ট সিস্টেম — ভায়োলেট + পাবলিক রিকোয়েস্ট লিস্ট (ফ্রেন্ড-স্টাইল, নিজস্ব লুক) */
            .req-input { background: #0A1220 !important; border: 1.5px solid #1D2C4A !important; }
            body.oled-mode .req-input { background: #030509 !important; }
            .req-input:focus { border-color: #A78BFA !important; box-shadow: 0 0 0 3px rgba(139, 92, 246, 0.15) !important; }
            .req-send { background: linear-gradient(90deg, #8B5CF6, #D946EF) !important; }
            .rq-item { background: #0C1526; border: 1px solid #1D2C4A; border-radius: 12px; padding: 11px 13px; margin-bottom: 9px; }
            body.oled-mode .rq-item { background: #030509; border-color: #101620; }
            .rq-title { font-size: 13px; font-weight: 800; color: #F8FAFC; line-height: 1.4; }
            .rq-title i { color: #A78BFA; margin-right: 5px; }
            .rq-meta { font-size: 11px; color: #93A5C8; margin-top: 4px; font-weight: 600; }
            .rq-meta b { color: #FBBF24; font-weight: 800; }
            .rq-ago { color: #34D399; }
            .rq-done { display: inline-block; margin-top: 6px; font-size: 10px; font-weight: 800; color: #34D399; background: rgba(52, 211, 153, 0.12); border: 1px solid rgba(52, 211, 153, 0.35); padding: 2px 8px; border-radius: 99px; }
            .rq-pend { display: inline-block; margin-top: 6px; font-size: 10px; font-weight: 800; color: #FBBF24; background: rgba(251, 191, 36, 0.1); border: 1px solid rgba(251, 191, 36, 0.3); padding: 2px 8px; border-radius: 99px; }
            .rq-new-btn { width: 100%; margin-top: 12px; background: linear-gradient(90deg, #8B5CF6, #D946EF); border: none; color: #fff; font-weight: 900; font-size: 13.5px; padding: 13px; border-radius: 12px; cursor: pointer; font-family: 'Inter', sans-serif; }
            .rq-new-btn:active { transform: scale(0.97); }
            .rq-list-link { width: 100%; margin-top: 8px; background: rgba(139, 92, 246, 0.1); border: 1px solid rgba(139, 92, 246, 0.4); color: #C4B5FD; font-weight: 800; font-size: 12.5px; padding: 11px; border-radius: 12px; cursor: pointer; font-family: 'Inter', sans-serif; }
            .rq-list-link:active { transform: scale(0.97); }

            /* 9) আসন্ন মুভি ব্যানার — ভায়োলেট টিন্ট + আপকামিং চিপের কাউন্ট-পিল */
            .upc-banner { border-color: rgba(139, 92, 246, 0.45) !important; }
            .upc-banner-txt { color: #C4B5FD !important; }
            .upc-chip b { background: rgba(167, 139, 250, 0.18); border-radius: 99px; padding: 1px 7px; font-size: 10px; font-weight: 800; margin-left: 2px; color: #C4B5FD; }
            .upc-chip.active b { background: rgba(255, 255, 255, 0.3); color: #fff; }

        </style>
    </head>
    <body>
        <div id="welcomeScreen"><div class="ws-brand">Movie Box</div><div class="ws-bn">মুভি বক্স জগতে স্বাগতম</div><div class="ws-spinner"></div></div>
        <header onclick="switchTab('home')"><div class="logo">Movie Box</div><button class="hdr-contact-btn" onclick="event.stopPropagation(); openContactMenu()" title="অ্যাডমিনের সাথে যোগাযোগ"><i class="fa-solid fa-headset"></i></button><button class="hdr-request-btn" onclick="event.stopPropagation(); openRequestModal()"><i class="fa-solid fa-envelope"></i> Request</button><button class="hdr-coin-btn" onclick="event.stopPropagation(); openCoinModal()" title="আপনার কয়েন"><span class="coin-icn">🪙</span><span id="hdrCoinBal">0</span></button></header>

        <!-- 📢 টেলিগ্রাম জয়েন + 18+ চ্যানেল — হেডারের ঠিক নিচে, সবার নজরে পড়া জায়গায় (মালিকের নির্দেশ) -->
        <div class="quick-links">
            <button class="ql-btn ql-tg" onclick="openTgLink('https://t.me/addlist/MwbWNafSFK4yZjhl')"><i class="fa-brands fa-telegram"></i> Telegram জয়েন করুন</button>
            <button class="ql-btn ql-18" onclick="openTgLink('https://t.me/+W5V9-mn08jMyYTE1')"><i class="fa-solid fa-triangle-exclamation"></i> 18+ চ্যানেল</button>
        </div>

        <!-- 💰 স্টিকি টপ ব্যানার (ছোট 320x50): হোমে স্ক্রল করলেও সবসময় উপরে থাকবে — নরমাল ক্যাটাগরিতে নরমাল অ্যাড, অ্যাডাল্ট ক্যাটাগরিতে অ্যাডাল্ট অ্যাড -->
        <div id="topAdBar">
            <!-- 🧠 CPM: অ্যাডাল্ট ক্যাটাগরির ব্যানার খালি — ক্যাটাগরি সুইচে JS দিয়ে মাউন্ট হয় (loadHomeMovies)।
                 পেজ-লোডে লুকানো অবস্থায় লোড হলে ইউজার কিছু না দেখেই মৃত ইম্প্রেশন জমত। -->
            <div id="homeBannerNormal">__BANNER_320__</div>
            <div id="homeBannerAdult" style="display:none;"></div>
        </div>

        <div id="tabHome" class="page-section active">
            <!-- 🎁 মিষ্টি-গিফট-বক্স ব্যানার (মালিকের ৭ম রাউন্ড): বক্স রেডি থাকলে হোমের একদম উপরে দেখা যাবে,
                 ৩ দিনের কুলডাউনে "পরবর্তী বক্স" কাউন্টডাউন দেখাবে — JS দিয়ে ভরা হয় (loadCoinPanel) -->
            <div id="giftBanner" onclick="openGiftModal()">
                <div>
                    <div class="gb-title">🎁 মিষ্টি গিফট বক্স!</div>
                    <div class="gb-sub" id="giftBannerSub">৩ বক্স থেকে যেকোনো একটা খুলুন — ৫ থেকে ২০ কয়েন জিতে নিন!</div>
                </div>
                <button class="gb-open-btn" id="giftBannerBtn" onclick="event.stopPropagation(); openGiftModal()">খুলুন 🎉</button>
            </div>
            <!-- 🔥 লাইভ-টিকার: কে মিষ্টি-বক্স খুলে কত কয়েন জিতেছে (সর্বশেষ ওপেন-ইভেন্ট ঘুরে ঘুরে দেখায়) —
                 tabHome-এর ভিতরে থাকায় অন্য ট্যাবে গেলে নিজে থেকেই লুকিয়ে যায় -->
            <div id="giftTicker" onclick="openGiftModal()"></div>
            <div class="search-box"><input type="text" id="searchInput" class="search-input" placeholder="🔎 ১-২ অক্ষর লিখে মুভি খুঁজুন..." oninput="debounceSuggest(this.value, 'suggestBoxHome')" onkeydown="if(event.key==='Enter'){ goSearchFromHome(); }"></div>
            <div id="suggestBoxHome" class="suggest-box"></div>
            <div class="cat-row">
                <div class="cat-chip active" onclick="filterCat('Home', this)">Home</div>
                <div class="cat-chip" onclick="filterCat('Bangla', this)">Bangla</div>
                <div class="cat-chip" onclick="filterCat('Bangla Dubbed', this)">Bangla Dubbed</div>
                <div class="cat-chip" onclick="filterCat('Hindi Dubbed', this)">Hindi Dubbed</div>
                <div class="cat-chip" onclick="filterCat('English', this)">English</div>
                <div class="cat-chip" onclick="filterCat('Web Series', this)">Web Series</div>
                <div class="cat-chip" onclick="filterCat('K-Drama', this)">K-Drama</div>
                <div class="cat-chip" onclick="filterCat('Anime', this)">Anime</div>
                <div class="cat-chip" onclick="filterCat('Horror', this)">Horror</div>
                <div class="cat-chip cat-chip-adult" onclick="verify18(this)">18+</div>
            </div>
            
            <!-- 🏠 হোম-ফিড এক্সট্রা সেকশন (ব্যানার/পিন/ট্রেন্ডিং/আজকের আপলোড/TMDB আপকামিং):
                 ক্যাটাগরি চিপে ক্লিক করলেই পুরোটা সাথে সাথে লুকিয়ে গিয়ে নিচে ক্যাটাগরির মুভি লিস্ট চলে আসবে —
                 ২৪ ঘণ্টা/আজকের পোস্ট স্ক্রল করে খুঁজতে হবে না (মালিকের নির্দেশ) -->
            <div id="homeFeedExtras">
            <!-- 📅 আসন্ন মুভি ব্যানার (নতুন): ক্লিক করলে আসন্ন ক্যাটালগ মোডাল — Alert অন করলে মুভি আপলোড হতেই বটে নোটিফিকেশন -->
            <div class="upc-banner" id="upcBanner" onclick="openUpcModal()">
                <div class="upc-banner-txt">📅 <b id="upcBannerCount">আসন্ন নতুন মুভি</b> আসছে (বাংলা/হিন্দি/তামিল/ইংরেজি/সাউথ) — এখনই Alert অন করে রাখুন!</div>
                <button class="upc-alert-btn" onclick="event.stopPropagation(); openUpcModal()">🔔 Alert</button>
            </div>

            <!-- 📌 পিন করা মুভি (সর্বোচ্চ ৫টা) — অটো-স্লাইড + ‹› অ্যারো + ডট; ফ্রেন্ড-স্টাইল ফ্ল্যাট —
                 কোনো বক্স-লেআউট নেই; পোস্টারের নিচে টাইটেল + ছোট Watch পিল (মালিকের নির্দেশ) -->
            <div class="spotlight-wrap" id="spotlightWrap" style="display:none;">
                <div class="sec-head-flex" style="margin-bottom: 8px;">
                    <div class="section-header" style="margin: 0; font-size: 16px;"><i class="fa-solid fa-thumbtack"></i> পিন করা মুভি</div>
                    <span style="font-size: 13px; font-weight: 800; color: #C4B5FD;">সাজেস্টেড ✨</span>
                </div>
                <div style="position: relative;">
                    <div id="spotlightSlider" class="spot-scroll"><div style="width: 100%; text-align: center; color: #64748b; padding: 60px 0;">Loading...</div></div>
                    <button class="spot-arrow prev" onclick="event.stopPropagation(); spotMove(-1)" aria-label="আগের মুভি">‹</button>
                    <button class="spot-arrow next" onclick="event.stopPropagation(); spotMove(1)" aria-label="পরের মুভি">›</button>
                </div>
                <div class="spot-dots" id="spotDots"></div>
            </div>

            <!-- ✅ TRENDING NOW SLIDER — ৭ দিনের টপ ট্রেন্ডিং + "সব দেখুন" -->
            <div class="trending-section-wrapper">
                <div class="sec-head-flex">
                    <div class="section-header" style="margin: 0;"><i class="fa-solid fa-fire"></i> ট্রেন্ডিং</div>
                    <button class="see-all-btn" onclick="showTrendAll()">সব দেখুন →</button>
                </div>
                <div class="trending-slider-container" id="trendingSlider">
                    <div style="width: 100%; text-align: center; color: #64748b; padding: 20px;">Loading...</div>
                </div>
            </div>

            <!-- 🆕 আজকের আপলোড (নতুন) — আজ যা যা আপলোড হয়েছে সব এই সেকশনে; "সব দেখুন" → ফুল লিস্ট -->
            <div class="trending-section-wrapper" id="todaySectionWrap" style="display:none;">
                <div class="sec-head-flex">
                    <div class="section-header" style="margin: 0;"><i class="fa-solid fa-calendar-day" style="color:#22d3ee;"></i> আজকের আপলোড <span class="today-count-badge" id="todayCountBadge" style="display:none;" title="আজ মোট কয়টা আপলোড হয়েছে"></span></div>
                    <button class="see-all-btn" onclick="showTodayAll()">সব দেখুন →</button>
                </div>
                <div class="trending-slider-container" id="todaySlider"></div>
            </div>

            <!-- 🕒 হিস্ট্রি-স্ট্রিপ হোম থেকে সরানো হয়েছে (মালিকের নির্দেশ) — হিস্ট্রির আলাদা ট্যাবই যথেষ্ট -->

            <!-- 🌐 TMDB লাইভ আপকামিং (বাংলা/হিন্দি/সাউথ/হলিউড) — কাউন্টডাউনসহ ক্যারোসেল (মালিকের দেওয়া কোড) -->
            <div id="tmdb-upcoming-root" style="font-family: 'Inter', system-ui, sans-serif; color: #fff; padding: 6px 4px 14px 4px; box-sizing: border-box; width: 100%; position: relative;">
              <div style="display: flex; align-items: center; justify-content: space-between; margin-bottom: 9px; padding: 0 4px;">
                <div style="display: flex; align-items: center; gap: 6px;">
                  <span style="font-size: 13px; font-weight: 800; background: linear-gradient(90deg, #22D3EE, #818CF8); -webkit-background-clip: text; -webkit-text-fill-color: transparent;">🔥 আপকামিং মুভি</span>
                </div>
                <button onclick="event.stopPropagation(); openUpcModal()" style="font-size: 10px; font-weight: 800; color: #67E8F9; background: rgba(34, 211, 238, 0.12); padding: 4px 10px; border-radius: 99px; border: 1px solid rgba(34, 211, 238, 0.4); cursor: pointer; white-space: nowrap; font-family: 'Inter', sans-serif;">ক্লিক করে বিস্তারিত দেখুন →</button>
              </div>
              <div id="tmdbChips" style="display: flex; flex-wrap: nowrap; overflow-x: auto; scrollbar-width: none; -webkit-overflow-scrolling: touch; gap: 6px; padding: 0 4px 8px 4px;"></div>
              <div id="tmdb-carousel" style="display: flex; gap: 9px; overflow-x: auto; scrollbar-width: none; -webkit-overflow-scrolling: touch; scroll-snap-type: x mandatory; padding: 2px 2px 8px 2px;">
                <div style="min-width: 104px; height: 156px; border-radius: 12px; background: rgba(29, 44, 74, 0.6); animation: pulse 1.5s infinite;"></div>
                <div style="min-width: 104px; height: 156px; border-radius: 12px; background: rgba(29, 44, 74, 0.6); animation: pulse 1.5s infinite;"></div>
                <div style="min-width: 104px; height: 156px; border-radius: 12px; background: rgba(29, 44, 74, 0.6); animation: pulse 1.5s infinite;"></div>
              </div>
              <!-- 🔧 বিস্তারিত মোডাল এখন ফিক্সড ওভারলে (স্ক্রিনের মাঝে) — আগে নিচের অংশে খুলত, অনেক সময় দেখাই যেত না -->
              <div id="tmdb-modal" onclick="if(event.target === this) window.closeUpcomingModal();" style="display: none; position: fixed; inset: 0; z-index: 9000; background: rgba(0,0,0,0.82); padding: 16px; box-sizing: border-box; align-items: center; justify-content: center;">
                <div style="background: #0C1526; border: 1px solid rgba(56,189,248,0.4); border-radius: 20px; padding: 14px; width: 100%; max-width: 420px; max-height: 82vh; overflow-y: auto; box-shadow: 0 20px 60px rgba(0,0,0,0.9); box-sizing: border-box;">
                <div style="display: flex; justify-content: space-between; align-items: flex-start; gap: 8px;">
                  <div style="display: flex; gap: 10px;">
                    <img id="modal-img" src="" style="width: 75px; height: 110px; border-radius: 12px; object-fit: cover; border: 1px solid rgba(255,255,255,0.15); flex-shrink: 0;" />
                    <div>
                      <span id="modal-lang" style="font-size: 9px; font-weight: 800; background: #0E7490; color: #fff; padding: 2px 6px; border-radius: 6px;"></span>
                      <h4 id="modal-title" style="margin: 4px 0 2px 0; font-size: 14px; font-weight: 800; color: #fff; line-height: 1.25;"></h4>
                      <p id="modal-date" style="margin: 0; font-size: 11px; font-weight: 700; color: #67E8F9;"></p>
                      <p id="modal-countdown" style="margin: 4px 0 0 0; font-size: 11px; font-weight: 800; color: #fb7185;"></p>
                    </div>
                  </div>
                  <button onclick="window.closeUpcomingModal()" style="background: rgba(255,255,255,0.1); border: none; color: #fff; width: 26px; height: 26px; border-radius: 50%; font-size: 14px; font-weight: bold; cursor: pointer; flex-shrink: 0;">✕</button>
                </div>
                <button id="tmdbAlertBtn" onclick="window.tmdbAlertToggle()" style="margin-top: 10px; width: 100%; background: linear-gradient(90deg, #22D3EE, #0EA5E9); border: none; color: #062A36; font-weight: 900; font-size: 12px; padding: 11px; border-radius: 12px; cursor: pointer; font-family: 'Inter', sans-serif;">🔔 রিলিজ অ্যালার্ট অন করুন</button>
                <div style="margin-top: 10px; background: rgba(34, 211, 238, 0.09); border: 1px solid rgba(34, 211, 238, 0.3); border-radius: 12px; padding: 8px 10px; font-size: 11px; color: #A5F3FC; line-height: 1.4;">
                  📢 <b>আপকামিং নোটিশ:</b> এটি একটি আপকামিং মুভি। থিয়েটার বা ওটিটি (OTT)-তে রিলিজ হওয়া মাত্রই আমাদের অ্যাপে ফুল HD কোয়ালিটিতে দেখতে পাবেন!
                </div>
                <div style="margin-top: 8px;">
                  <p style="margin: 0 0 3px 0; font-size: 11px; font-weight: 700; color: #94a3b8;">কাহিনী সংক্ষেপ:</p>
                  <p id="modal-overview" style="margin: 0; font-size: 11px; color: #cbd5e1; line-height: 1.45; max-height: 180px; overflow-y: auto;"></p>
                </div>
                </div>
              </div>
            </div>
            </div><!-- /homeFeedExtras -->

            <style>
              #tmdb-carousel::-webkit-scrollbar { display: none; }
              #tmdbChips::-webkit-scrollbar { display: none; }
              @keyframes tmdbPulse { 0%, 100% { opacity: 0.4; } 50% { opacity: 0.8; } }
              .tmdb-card {
                min-width: 104px;
                max-width: 104px;
                scroll-snap-align: start;
                border-radius: 12px;
                overflow: hidden;
                background: rgba(10, 18, 32, 0.95);
                border: 1px solid #1D2C4A;
                box-shadow: 0 8px 20px rgba(0,0,0,0.5);
                flex-shrink: 0;
                position: relative;
                cursor: pointer;
                transition: transform 0.15s ease, border-color 0.15s ease;
              }
              .tmdb-card:active { transform: scale(0.96); border-color: #22D3EE; }
              /* 🎛 আপকামিং ক্যাটাগরি চিপ — বাংলা/হিন্দি/সাউথ/তামিল/মালায়ালম/ইংরেজি/কোরিয়ান/Netflix */
              .tmdb-chip { background: #0C1526; border: 1px solid #1D2C4A; color: #A9B7D6; font-size: 10.5px; font-weight: 800; padding: 5px 11px; border-radius: 999px; cursor: pointer; white-space: nowrap; flex-shrink: 0; font-family: 'Inter', sans-serif; }
              .tmdb-chip.active { background: linear-gradient(135deg, #22D3EE, #6366F1); color: #fff; border-color: transparent; box-shadow: 0 3px 10px rgba(34, 211, 238, 0.3); }
            </style>

            <script>
            (function() {
              const TMDB_KEY = "7dc544d9253bccc3cfecc1c677f69819"; // 💡 নিজের TMDB API কী থাকলে এখানে বদলে দিন (themoviedb.org থেকে ফ্রি)
              const LANG_MAP = {
                bn: "🇧🇩 বাংলা",
                hi: "🇮🇳 Hindi",
                te: "🇮🇳 Telugu",
                ta: "🇮🇳 Tamil",
                ml: "🇮🇳 Malayalam",
                kn: "🇮🇳 Kannada",
                en: "🌐 English",
                ko: "🇰🇷 Korean"
              };

              let ALL_LOADED_MOVIES = {};
              let autoScrollTimer = null;
              let isModalOpen = false;

              function getDiffDays(relDateStr) {
                const today = new Date();
                today.setHours(0, 0, 0, 0);
                const rel = new Date(relDateStr);
                rel.setHours(0, 0, 0, 0);
                return Math.ceil((rel - today) / (1000 * 60 * 60 * 24));
              }

              function getBadgeText(diff) {
                if (diff <= 0) return "🔥 Releasing today!";  /* 🛠 মালিকের রিকোয়েস্ট: কাউন্টডাউন ইংরেজিতে (টাইটেল/মেটা ইংরেজি) */
                if (diff === 1) return "⚡ Releasing tomorrow!";
                if (diff === 2) return "⏰ 2 days left";
                if (diff === 3) return "⏰ 3 days left";
                return "⏰ " + diff + " days left";
              }

              function formatDisplayDate(dateStr) {
                try {
                  const d = new Date(dateStr);
                  return d.toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric" });  /* 🛠 মালিকের রিকোয়েস্ট: আপকামিং রিলিজ-তারিখ ইংরেজিতে — "10 Dec 2026" */
                } catch {
                  return dateStr;
                }
              }

              window.openUpcomingDetails = function(id) {
                const m = ALL_LOADED_MOVIES[id];
                if (!m) return;
                isModalOpen = true;
                window.__tmdbCurrent = m;

                document.getElementById("modal-img").src = "https://image.tmdb.org/t/p/w342" + m.poster_path;
                document.getElementById("modal-title").innerText = m.title;
                document.getElementById("modal-lang").innerText = LANG_MAP[m.original_language] || m.original_language.toUpperCase();
                document.getElementById("modal-date").innerText = "📅 রিলিজ: " + formatDisplayDate(m.release_date);
                document.getElementById("modal-countdown").innerText = "⏳ কাউন্টডাউন: " + getBadgeText(m.diffDays);
                document.getElementById("modal-overview").innerText = m.overview || "এই মুভির কাহিনী সংক্ষেপ এখনো প্রকাশ করা হয়নি। খুব শীঘ্রই আপডেট করা হবে!";
                const ab = document.getElementById("tmdbAlertBtn");
                if (ab) { const on = myAlerts.indexOf('tmdb_' + m.id) !== -1; ab.textContent = on ? '🔔 Alert অন আছে ✓' : '🔔 রিলিজ অ্যালার্ট অন করুন'; ab.style.background = on ? 'linear-gradient(90deg, #059669, #10b981)' : 'linear-gradient(90deg, #22D3EE, #0EA5E9)'; }

                const modal = document.getElementById("tmdb-modal");
                modal.style.display = "flex";
              };

              // 🔔 TMDB আপকামিং মুভিতে রিলিজ-অ্যালার্ট — মুভি আপলোড হতেই বট ইউজারকে জানিয়ে দেবে
              window.tmdbAlertToggle = async function() {
                const m = window.__tmdbCurrent; if (!m) return;
                const key = 'tmdb_' + m.id;
                try {
                  const res = await fetch("/api/alert/toggle", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ initData: INIT_DATA, upc_id: key, title: m.title || '' }) });
                  const d = await res.json();
                  if (d && d.ok) {
                    if (d.on) { myAlerts.push(key); mbVibrate('success'); tg.showAlert('🔔 Alert অন করা হয়েছে! মুভিটা অ্যাপে আপলোড হতেই বট আপনাকে জানিয়ে দেবে। 🎬'); }
                    else { myAlerts = myAlerts.filter(function(x) { return x !== key; }); tg.showAlert('🔕 Alert বন্ধ করা হয়েছে।'); }
                    const ab = document.getElementById("tmdbAlertBtn");
                    if (ab) { ab.textContent = d.on ? '🔔 Alert অন আছে ✓' : '🔔 রিলিজ অ্যালার্ট অন করুন'; ab.style.background = d.on ? 'linear-gradient(90deg, #059669, #10b981)' : 'linear-gradient(90deg, #22D3EE, #0EA5E9)'; }
                  } else tg.showAlert('⚠️ Alert সেভ করা যায়নি, আবার চেষ্টা করুন।');
                } catch(e) { tg.showAlert('⚠️ নেটওয়ার্ক সমস্যা!'); }
              };

              window.closeUpcomingModal = function() {
                isModalOpen = false;
                document.getElementById("tmdb-modal").style.display = "none";
              };

              // 🌐 আপকামিং ক্যাটাগরি — সব ডেটাই TMDB API থেকে; Netflix = অরিজিনাল-মুভি + অরিজিনাল-সিরিজ +
              // watch-provider-ঘোষিত (US/IN) — চার সোর্সের ইউনিয়ন (বিস্তারিত নিচে fetchUpcoming-এ)
              const TMDB_CATS = [
                { key: "all", label: "সব" },
                { key: "nflx", label: "Netflix" },  /* 🛠 মালিকের রিকোয়েস্ট: Netflix সবার শেষে ছিল — এখন "সব"-এর পরে সবার সামনে */
                { key: "bn", label: "বাংলা" },
                { key: "hi", label: "হিন্দি" },
                { key: "south", label: "সাউথ" },
                { key: "ta", label: "তামিল" },
                { key: "ml", label: "মালায়ালম" },
                { key: "en", label: "ইংরেজি" },
                { key: "ko", label: "কোরিয়ান" }
              ];
              window.__tmdbCat = "all";

              function tmdbLangLabel(m) {
                const l = m.original_language;
                if (l === "bn") return "🇧🇩 বাংলা";
                if (l === "hi") return "🇮🇳 হিন্দি";
                if (l === "te") return "🇮🇳 সাউথ";
                if (l === "ta") return "🇮🇳 তামিল";
                if (l === "ml") return "🇮🇳 মালায়ালম";
                if (l === "kn") return "🇮🇳 কন্নড়";
                if (l === "ko") return "🇰🇷 কোরিয়ান";
                return "🌍 " + (l || "").toUpperCase();
              }

              function renderTmdbChips() {
                const row = document.getElementById("tmdbChips");
                if (!row) return;
                row.innerHTML = TMDB_CATS.map(function(c) {
                  return '<button class="tmdb-chip' + (window.__tmdbCat === c.key ? ' active' : '') + '" onclick="window.tmdbFilter(\\'' + c.key + '\\')">' + c.label + '</button>';
                }).join("");
              }

              window.tmdbFilter = function(cat) {
                window.__tmdbCat = cat;
                renderTmdbChips();
                renderTmdbList();
                const box = document.getElementById("tmdb-carousel");
                if (box) box.scrollTo({ left: 0, behavior: "smooth" });
              };

              function renderTmdbList() {
                const box = document.getElementById("tmdb-carousel");
                if (!box) return;
                const cat = window.__tmdbCat;
                const all = window.__tmdbAll || [];
                const displayList = cat === "all" ? all.slice(0, 16) : all.filter(function(m) { return m.cat === cat; }).slice(0, 16);
                if (!displayList.length) {
                  box.innerHTML = '<div style="min-width: 100%; text-align: center; color: #64748b; padding: 16px; font-size: 11px;">এই ক্যাটাগরিতে এখনো কোনো আসন্ন মুভি পাওয়া যায়নি 🎬</div>';
                  return;
                }
                box.innerHTML = displayList.map(m => {
                  const poster = "https://image.tmdb.org/t/p/w342" + m.poster_path;
                  const lang = tmdbLangLabel(m);
                  const countdown = getBadgeText(m.diffDays);
                  const relDate = formatDisplayDate(m.release_date);

                  return '<div class="tmdb-card" onclick="window.openUpcomingDetails(' + m.id + ')">' +
                    '<div style="position: relative; width: 100%; height: 112px; overflow: hidden; background: #0A1220;">' +
                    '<img src="' + poster + '" loading="lazy" style="width: 100%; height: 100%; object-fit: cover; display: block;" />' +
                    '<span style="position: absolute; top: 4px; left: 4px; font-size: 7.5px; font-weight: 800; background: rgba(4,9,18,0.85); color: #7DD3FC; padding: 1.5px 4px; border-radius: 4px; border: 1px solid rgba(56,189,248,0.45); backdrop-filter: blur(4px);">' + lang + '</span>' +
                    '<span style="position: absolute; top: 4px; right: 4px; font-size: 7.5px; font-weight: 800; background: linear-gradient(90deg, rgba(245,158,11,0.95), rgba(239,68,68,0.95)); color: #fff; text-align: center; padding: 1.5px 3.5px; border-radius: 4px; box-shadow: 0 2px 6px rgba(0,0,0,0.7); white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">' + countdown + '</span>' +
                    '</div>' +
                    '<div style="padding: 6px 5px 7px 5px;">' +
                    '<div style="font-size: 10px; font-weight: 700; line-height: 1.25; color: #fff; white-space: nowrap; overflow: hidden; text-overflow: ellipsis;">' + m.title + '</div>' +
                    '<div style="font-size: 9px; color: #8a8a94; margin-top: 2px;">📅 ' + relDate + '</div>' +
                    '</div>' +
                    '</div>';
                }).join("");
              }

              async function fetchUpcoming() {
                const now = new Date();
                const todayStr = now.toISOString().split("T")[0];
                const limit18 = new Date(now.getTime() + 18 * 86400000).toISOString().split("T")[0];
                const limit90 = new Date(now.getTime() + 90 * 86400000).toISOString().split("T")[0];
                const limit180 = new Date(now.getTime() + 180 * 86400000).toISOString().split("T")[0];

                const dq = "&primary_release_date.gte=" + todayStr + "&primary_release_date.lte=";
                const dqT = "&first_air_date.gte=" + todayStr + "&first_air_date.lte=";
                const q = (params) => "https://api.themoviedb.org/3/discover/movie?api_key=" + TMDB_KEY + params;
                const qt = (params) => "https://api.themoviedb.org/3/discover/tv?api_key=" + TMDB_KEY + params;
                const urls = [
                  /* 🇧🇩 বাংলা-ফিক্স (মালিকের রিকোয়েস্ট): আগে শুধু language=bn (মূলত কলকাতা) + region=BD
                     আপকামিং-এন্ডপয়েন্ট ছিল — শাকিব খান/সিয়ামদের বাংলাদেশি মুভি আর বাংলা নাটক-ওয়েব-সিরিজ
                     আসত না। এখন চার সোর্স: (১) language=bn+region=BD থিয়েটার, (২) বাংলাদেশি প্রোডাকশন
                     মুভি (origin_country=BD), (৩) বাংলাদেশি নাটক/ওয়েব-সিরিজ (TV, origin_country=BD),
                     (৪) region=BD আপকামিং — বাংলা(BD+কলকাতা মিলে) সেকশন এখন ভরা থাকবে */
                  { cat: "bn", url: q("&with_original_language=bn&region=BD" + dq + limit90 + "&sort_by=popularity.desc&page=1") },
                  { cat: "bn", url: q("&with_origin_country=BD" + dq + limit180 + "&sort_by=popularity.desc&page=1") },
                  { cat: "bn", tv: true, url: qt("&with_origin_country=BD" + dqT + limit180 + "&sort_by=popularity.desc&page=1") },
                  { cat: "bn", url: "https://api.themoviedb.org/3/movie/upcoming?api_key=" + TMDB_KEY + "&region=BD&page=1" },
                  { cat: "hi", url: q("&with_original_language=hi" + dq + limit90 + "&sort_by=popularity.desc&page=1") },
                  { cat: "south", url: q("&with_original_language=te|kn" + dq + limit90 + "&sort_by=popularity.desc&page=1") },
                  { cat: "ta", url: q("&with_original_language=ta" + dq + limit90 + "&sort_by=popularity.desc&page=1") },
                  { cat: "ml", url: q("&with_original_language=ml" + dq + limit90 + "&sort_by=popularity.desc&page=1") },
                  { cat: "ko", url: q("&with_original_language=ko" + dq + limit90 + "&sort_by=popularity.desc&page=1") },
                  { cat: "en", url: q("&with_original_language=en" + dq + limit18 + "&sort_by=popularity.desc&page=1") },
                  /* 🛠 Netflix ফিক্স (মালিকের সবচেয়ে জরুরি রিকোয়েস্ট): TMDB-তে Netflix-এর ভবিষ্যৎ স্ট্রিমিং-ডেটা
                     provider-ফিল্টারে কার্যত খালি (টেস্টে প্রমাণিত) — তাই Netflix = চার সোর্সের ইউনিয়ন:
                     (১) Netflix অরিজিনাল মুভি (কোম্পানি 178464), (২) Netflix অরিজিনাল ওয়েব সিরিজ (TV),
                     (৩+৪) watch-provider-ঘোষিত আসন্ন (US + IN) */
                  { cat: "nflx", url: q("&with_companies=178464" + dq + limit180 + "&sort_by=popularity.desc&page=1") },
                  { cat: "nflx", tv: true, url: qt("&with_companies=178464" + dqT + limit180 + "&sort_by=popularity.desc&page=1") },
                  { cat: "nflx", url: q("&with_watch_providers=8&watch_region=US" + dq + limit180 + "&sort_by=popularity.desc&page=1") },
                  { cat: "nflx", url: q("&with_watch_providers=8&watch_region=IN" + dq + limit180 + "&sort_by=popularity.desc&page=1") }
                ];

                try {
                  const responses = await Promise.all(urls.map(function(u) { return fetch(u.url).then(r => r.json()).catch(() => ({ results: [] })); }));
                  const combinedPool = [];
                  responses.forEach(function(r, i) {
                    (r.results || []).slice(0, 12).forEach(function(m) {
                      /* 🆕 Netflix-সিরিজ (TV) আইটেম নরমালাইজ: name→title, first_air_date→release_date,
                         id-কে 9000000+ নেমস্পেস — মুভি-আইডির সাথে কনফ্লিক্ট হবে না, মোডাল/অ্যালার্ট একইভাবে চলবে */
                      if (urls[i].tv && m.name) { m.title = m.name; m.release_date = m.first_air_date; m.id = 9000000 + m.id; }
                      combinedPool.push({ movie: m, cat: urls[i].cat });
                    });
                  });

                  const seen = new Set();
                  const unique = [];
                  for (const item of combinedPool) {
                    const m = item.movie;
                    if (!seen.has(m.id) && m.poster_path && m.release_date && m.release_date >= todayStr) {
                      seen.add(m.id);
                      m.diffDays = getDiffDays(m.release_date);
                      m.cat = item.cat;
                      ALL_LOADED_MOVIES[m.id] = m;
                      unique.push(m);
                    }
                  }

                  unique.sort((a, b) => {
                    const isRegA = ["bn", "hi", "te", "ta", "ml", "kn"].includes(a.original_language);
                    const isRegB = ["bn", "hi", "te", "ta", "ml", "kn"].includes(b.original_language);
                    if (a.diffDays <= 3 && b.diffDays > 3) return -1;
                    if (b.diffDays <= 3 && a.diffDays > 3) return 1;
                    if (isRegA && !isRegB) return -1;
                    if (!isRegA && isRegB) return 1;
                    return a.diffDays - b.diffDays;
                  });

                  window.__tmdbAll = unique.slice(0, 90); /* 🆕 ইউনিফাইড ক্যাটালগ মোডালের জন্যও পুরো লিস্ট জমা */
                  renderTmdbChips();
                  if (!unique.length) {
                    document.getElementById("tmdb-upcoming-root").style.display = "none";
                    return;
                  }
                  renderTmdbList();

                  const box = document.getElementById("tmdb-carousel");
                  let isTouching = false;
                  box.addEventListener("touchstart", () => isTouching = true, { passive: true });
                  box.addEventListener("touchend", () => setTimeout(() => isTouching = false, 2500), { passive: true });

                  clearInterval(autoScrollTimer);
                  autoScrollTimer = setInterval(() => {
                    if (isTouching || isModalOpen || !box.children.length) return;
                    if (box.scrollLeft + box.clientWidth >= box.scrollWidth - 10) {
                      box.scrollTo({ left: 0, behavior: "smooth" });
                    } else {
                      box.scrollBy({ left: 113, behavior: "smooth" });
                    }
                  }, 3500);

                } catch (e) {
                  document.getElementById("tmdb-upcoming-root").style.display = "none";
                }
              }

              fetchUpcoming();
            })();
            </script>

            <!-- ✅ RECENTLY ADDED HEADER — ক্যাটাগরি ক্লিক করলে এই হেডারেই ক্যাটাগরির নাম বসে যায় (যেমন: 🇧🇩 বাংলা মুভি) -->
            <div style="padding: 0 15px 10px 15px;">
                <div class="section-header" style="margin-bottom: 5px; margin-left: 0px;">
                    <i class="fa-solid fa-clock" id="recentlyHeaderIcon"></i><span id="recentlyHeaderText">Recently Added</span>
                </div>
            </div>

            <div class="movie-list" id="movieListHome"><div class="skeleton"></div><div class="skeleton"></div></div>
            <div id="paginationHome" class="pagination-container"></div>
        </div>

        <div id="tabSearch" class="page-section"><div class="search-box" style="padding-top:15px;"><input type="text" id="searchInputMain" class="search-input" placeholder="🔎 ১-২ অক্ষর লিখলেই সাজেশন আসবে..." oninput="debounceSuggest(this.value, 'suggestBoxMain'); searchMovies();"></div><div id="suggestBoxMain" class="suggest-box"></div><div class="movie-list" id="movieListSearch"></div><div id="paginationSearch" class="pagination-container"></div></div>
        <div id="tabFav" class="page-section"><h3 style="padding: 15px; color: #fbbf24;">❤️ ফেভারিট</h3><div class="movie-list" id="movieListFav"></div><h3 style="padding: 15px; color: #38bdf8;">💾 সেভ লেটার</h3><div class="movie-list" id="movieListSaved"></div></div>
        
        <!-- 🕒 হিস্ট্রি ট্যাব (নতুন — Surprise ট্যাবের বদলে) -->
        <div id="tabHistory" class="page-section">
            <div class="details-topbar">
                <button class="back-btn" onclick="switchTab('home')"><i class="fa-solid fa-arrow-left"></i></button>
                <div class="details-topbar-title">🕒 আপনার দেখার হিস্ট্রি — মোট <span id="histCountNum">০</span>টি</div>
            </div>
            <div class="sec-head-flex" style="padding: 10px 15px 6px;">
                <span style="font-size: 12px; color: #7c8db5; font-weight: 600;">আপনি এ পর্যন্ত যত মুভি খুলেছেন সব এখানে জমা থাকে</span>
                <button class="see-all-btn clear-btn" onclick="clearHistory(this)">🧹 ক্লিয়ার</button>
            </div>
            <div class="movie-list" id="movieListHistory"></div>
        </div>

        <!-- 🔥 ৭ দিনের টপ ট্রেন্ডিং ফুল-লিস্ট ("সব দেখুন" থেকে আসে) -->
        <div id="tabTrendAll" class="page-section">
            <div class="details-topbar">
                <button class="back-btn" onclick="switchTab('home')"><i class="fa-solid fa-arrow-left"></i></button>
                <div class="details-topbar-title">🔥 ৭ দিনের টপ ট্রেন্ডিং</div>
            </div>
            <div class="movie-list" id="movieListTrendAll" style="padding-top: 10px;"></div>
        </div>

        <!-- 🆕 আজকের আপলোড ফুল-লিস্ট ("সব দেখুন" থেকে আসে) -->
        <div id="tabToday" class="page-section">
            <div class="details-topbar">
                <button class="back-btn" onclick="switchTab('home')"><i class="fa-solid fa-arrow-left"></i></button>
                <div class="details-topbar-title" id="todayAllTitle">🆕 আজকের আপলোড</div>
            </div>
            <div class="movie-list" id="movieListToday" style="padding-top: 10px;"></div>
        </div>

        <div id="tabProfile" class="page-section">
            <div class="profile-card">
                <div style="text-align: center; margin-bottom: 20px;"><h2 id="profileName">User</h2></div>
                <button class="profile-action-btn btn-dark-mode" onclick="toggleOledMode()">🌙 ডার্ক মোড (OLED) <span id="darkModeStatus">OFF</span></button>
                <a href="https://facebook.com/" class="profile-action-btn btn-fb" target="_blank">📘 Facebook Group</a>
                <a href="https://t.me/addlist/MwbWNafSFK4yZjhl" class="profile-action-btn btn-main-ch" target="_blank">🚀 Main Channel</a>
                <a href="https://t.me/+W5V9-mn08jMyYTE1" class="profile-action-btn btn-18-ch" target="_blank">🔴 18+ Channel</a>
                <a href="#" class="profile-action-btn btn-sax-grp" target="_blank">🔥 Sax Group</a>
            </div>
        </div>

        <!-- 🧹 ভাসমান Telegram/18+ বাটন দুটো সরানো হয়েছে (মালিকের নির্দেশ) — চ্যানেল-লিংক প্রোফাইল পেজে আছে -->

        <div class="bottom-nav">
            <button class="nav-item active" onclick="switchTab('home', this)"><i class="fa-solid fa-house"></i>Home</button>
            <button class="nav-item" onclick="switchTab('history', this)"><i class="fa-solid fa-clock-rotate-left"></i>History</button>
            <button class="nav-item" onclick="switchTab('search', this)"><i class="fa-solid fa-magnifying-glass"></i>Search</button>
            <button class="nav-item" onclick="switchTab('fav', this)"><i class="fa-solid fa-heart"></i>Saved</button>
            <button class="nav-item" onclick="switchTab('profile', this)"><i class="fa-solid fa-user"></i>Profile</button>
        </div>

        <!-- 📅 আপকামিং মুভি ক্যাটালগ মোডাল (আপগ্রেড): ভাষা-ভিত্তিক ক্যাটাগরি চিপ (বাংলা/হিন্দি/তামিল/তেলেগু/মালয়ালম/ইংরেজি/কোরিয়ান)
             + অ্যাডমিন-যোগ করা + TMDB লাইভ আপকামিং — সব একসাথে + প্রতিটা মুভিতে 🔔 Alert টগল -->
        <div id="upcModal" class="modal">
            <div class="modal-content">
                <button class="close-icon" onclick="closeModal('upcModal')"><i class="fa-solid fa-xmark"></i></button>
                <h2 style="color:#7dd3fc; font-size: 18px;">📅 আপকামিং মুভি ক্যাটালগ</h2>
                <div class="upc-note">📢 <b>Alert কিভাবে কাজ করে?</b> আপনি যখনই কোনো মুভিতে <b>🔔 Alert</b> বাটনে ক্লিক করবেন — সেই মুভিটা আমাদের অ্যাপে আপলোড করা হওমাত্রই <b>সাথে সাথে আপনার কাছে নোটিফিকেশন (Alert) চলে যাবে!</b> তাই প্রিয় মুভিগুলোতে আগেই Alert অন করে রাখুন। 🔔</div>
                <!-- 🏷️ ফ্রেন্ড-স্টাইল গ্রুপ-চিপ (সংখ্যাসহ): সব / বাংলা / হিন্দি / হিন্দি-সাউথ / ইংলিশ / অন্যান্য — চিপগুলো JS থেকে সংখ্যা ধরে বানানো হয় -->
                <div class="upc-chips" id="upcChips"></div>
                <div class="upc-grid" id="upcGrid"><div style="grid-column: 1/-1; text-align: center; color: #64748b; padding: 20px;">লোড হচ্ছে...</div></div>
            </div>
        </div>

        <!-- 📩 মুভি রিকোয়েস্ট মোডাল: ইউজারের চাওয়া মুভি সরাসরি অ্যাডমিনের প্যানেলে + নিচে পাবলিক রিকোয়েস্ট লিস্ট লিংক -->
        <!-- 💰 কয়েন-প্যানেল (হেডারের 🪙 ব্যাজে ক্লিক করলে খোলে): ব্যালেন্স + ডেইলি-বোনাস + রেফার + VIP কিনুন —
             মালিকের ৭ম রাউন্ড; টাকা-তোলা/স্ট্রিক/স্পিন ইচ্ছাকৃতভাবে নেই (মালিকের নির্দেশ: "মার্ক করা গুলোই শুধু") -->
        <div id="coinModal" class="modal">
            <div class="modal-content">
                <button class="close-icon" onclick="closeModal('coinModal')"><i class="fa-solid fa-xmark"></i></button>
                <h2 style="color:#FBBF24; font-size: 18px;">🪙 আপনার কয়েন সেন্টার</h2>
                <div class="coin-bal-card">
                    <div>
                        <div style="font-size: 11px; color: #94A3B8; font-weight: 700;">ব্যালেন্স</div>
                        <div class="coin-bal-num">🪙 <span id="coinBalNum">0</span></div>
                    </div>
                    <div class="coin-vip-chip" id="coinVipChip">Free Member</div>
                </div>
                <div class="coin-row">
                    <div>
                        <div class="coin-row-title">🎁 ডেইলি বোনাস</div>
                        <div class="coin-row-sub">প্রতিদিন ১ বার ক্লেইম করুন — <b style="color:#FBBF24;">+৫ কয়েন</b> ফ্রি!</div>
                    </div>
                    <span id="bonusSlot"></span>
                </div>
                <!-- 🆕 মালিকের ১১শ রাউন্ড (স্ক্রিনশট-৭): বিজ্ঞাপন দেখে কয়েন — প্রতিবার +৫, দিনে ৩ বার,
                     শেষ হলে ১২ ঘণ্টা কুলডাউন ("১২ ঘণ্টা পর আবার বিজ্ঞাপন দেখে আনলক করতে পারবেন") -->
                <div class="coin-row" id="adcoinRow" style="display:none;">
                    <div>
                        <div class="coin-row-title">📺 বিজ্ঞাপন দেখে কয়েন</div>
                        <div class="coin-row-sub" id="adcoinSub">প্রতিবার <b style="color:#FBBF24;">+৫ কয়েন</b> — আজ: ০/৩</div>
                    </div>
                    <span id="adcoinSlot"></span>
                </div>
                <div class="coin-row" style="display: block;">
                    <div class="coin-row-title">👥 রেফার করুন — উভয়েই কয়েন পাবেন!</div>
                    <div class="coin-row-sub">আপনার লিঙ্ক দিয়ে বন্ধু জয়েন করলে <b style="color:#FBBF24;">আপনি +১৫, বন্ধু +১৫ কয়েন</b> পাবেন। লিঙ্কটা কপি করে বন্ধুদের পাঠান! (রেফার করেছেন: <span id="referCountTxt">0</span> জন)</div>
                    <div class="ref-link-row">
                        <input type="text" class="ref-link-inp" id="refLinkInp" readonly onclick="copyRefLink()">
                        <button class="ref-copy-btn" onclick="copyRefLink()">Copy</button>
                    </div>
                </div>
                <!-- 🎯 ফ্রি-VIP প্রোগ্রাম (মালিকের ৯ম রাউন্ড, স্ক্রিনশট-৪): প্রতি ৩ রেফার = ১ দিন ফ্রি VIP —
                     রেফারেন্স অ্যাপের আইডিয়া, আমাদের স্টাইলে (প্রগ্রেস-বারসহ); সার্ভার নিজেই অটো-গ্র্যান্ট করে -->
                <div class="coin-row" style="display: block;">
                    <div class="coin-row-title" style="display: flex; justify-content: space-between; align-items: center;">🎯 ফ্রি VIP প্রোগ্রাম <span class="freevip-prog" id="freevipProg">0/3 ইনভাইট</span></div>
                    <div class="freevip-bar"><div class="freevip-fill" id="freevipFill" style="width: 0%;"></div></div>
                    <div class="coin-row-sub" id="freevipSub">আর মাত্র ৩ জন বন্ধুকে রেফার করলেই অটোমেটিক ১ দিনের ফ্রি VIP পাবেন!</div>
                </div>
                <div style="margin-top: 14px; font-size: 13px; font-weight: 900; color: #FBBF24;">👑 VIP কিনুন <span style="font-size: 10px; font-weight: 700; color: #94A3B8;">— ১০০% অ্যাড-ফ্রি, সব মুভি এক ট্যাপে</span></div>
                <div id="vipPlans"></div>
            </div>
        </div>

        <!-- 🎁 মিষ্টি-গিফট-বক্স মোডাল: ৩ বক্স → ১টা বাছাই → সব রিভিল → "দারুণ! ফিরে যান" (মালিকের নির্দেশমতো) -->
        <div id="giftModal" class="modal">
            <div class="modal-content">
                <button class="close-icon" onclick="closeModal('giftModal')"><i class="fa-solid fa-xmark"></i></button>
                <h2 style="color:#E9D5FF; font-size: 18px;">🎁 মিষ্টি গিফট বক্স!</h2>
                <div style="font-size: 12px; color: #C4B5FD; line-height: 1.7; margin-top: 8px;">নিচের ৩টা বক্সের যেকোনো <b>একটা</b> বেছে নিন — <b style="color:#FBBF24;">৫ থেকে ২০ কয়েন</b> জিতে নিন! জ্যাকপট আরো বড় 🍀</div>
                <div class="gift-boxes" id="giftBoxes">
                    <div class="gift-box" onclick="pickGiftBox(0)"><div class="gbx-icn">🎁</div><div class="gbx-label">বক্স ১</div></div>
                    <div class="gift-box" onclick="pickGiftBox(1)"><div class="gbx-icn">🎁</div><div class="gbx-label">বক্স ২</div></div>
                    <div class="gift-box" onclick="pickGiftBox(2)"><div class="gbx-icn">🎁</div><div class="gbx-label">বক্স ৩</div></div>
                </div>
                <div id="giftResult" style="display: none; margin-top: 12px;"></div>
                <button id="giftBackBtn" onclick="closeGiftBack()" style="display: none; width: 100%; margin-top: 12px; background: linear-gradient(135deg, #F59E0B, #D97706); color: #FFF8E1; border: none; padding: 13px; border-radius: 14px; font-weight: 900; font-size: 14px; cursor: pointer; font-family: 'Inter', sans-serif;">🎉 দারুণ! ফিরে যান</button>
            </div>
        </div>

        <div id="reqModal" class="modal">
            <div class="modal-content">
                <button class="close-icon" onclick="closeModal('reqModal')"><i class="fa-solid fa-xmark"></i></button>
                <h2 style="color:#C4B5FD; font-size: 18px;">📩 মুভি / ভিডিও রিকোয়েস্ট করুন</h2>
                <div style="background: rgba(139, 92, 246, 0.09); border: 1px solid rgba(139, 92, 246, 0.4); border-radius: 12px; padding: 10px 12px; font-size: 11.5px; color: #DDD6FE; line-height: 1.6; margin-top: 10px; text-align: left;">
                  ⚠️ <b>রিকোয়েস্টের আগে:</b> মুভির <b>সঠিক নাম</b>টা Google-এ সার্চ করে নিন (নাম+পোস্টার মিলিয়ে নিন) → তারপর অ্যাপে সার্চ করুন → <b>না পেলে তবেই রিকোয়েস্ট করুন।</b> সঠিক নাম দিলে আপলোড দ্রুত হয়! ✅
                </div>
                <button onclick="searchFromRequest()" style="width: 100%; margin-top: 10px; background: #0C1526; border: 1px solid rgba(139, 92, 246, 0.5); color: #C4B5FD; font-weight: 800; font-size: 12.5px; padding: 11px; border-radius: 12px; cursor: pointer; font-family: 'Inter', sans-serif;"><i class="fa-solid fa-magnifying-glass"></i> 🔍 অ্যাপে সার্চ করে দেখুন</button>
                <input type="text" id="reqTitle" class="req-input" placeholder="🎬 মুভির নাম লিখুন..." maxlength="120">
                <input type="text" id="reqYear" class="req-input" placeholder="📅 রিলিজ সাল — অপশনাল (যেমন: ২০২৬)" maxlength="6" inputmode="numeric" style="margin-top:8px;">
                <button class="req-send" onclick="sendRequest()"><i class="fa-solid fa-paper-plane"></i> 🚀 রিকোয়েস্ট পাঠান</button>
                <button class="rq-list-link" onclick="closeModal('reqModal'); openReqListModal()"><i class="fa-solid fa-clipboard-list"></i> 📋 সব রিকোয়েস্ট লিস্ট দেখুন</button>
            </div>
        </div>

        <!-- 🎧 অ্যাডমিন কন্টাক্ট-মেনু (Request-এর পাশের বাটন): ৪টা অপশন — সব ক'টাই অ্যাডমিনের
             টেলিগ্রামে সরাসরি মেসেজ খোলে; ইউজারনেম অ্যাডমিন প্যানেল / বট কমান্ড /setcontact দিয়ে বদলানো যায় -->
        <div id="contactModal" class="modal">
            <div class="modal-content">
                <button class="close-icon" onclick="closeModal('contactModal')"><i class="fa-solid fa-xmark"></i></button>
                <h2 style="color:#C4B5FD; font-size: 18px;">🎧 অ্যাডমিনের সাথে যোগাযোগ</h2>
                <p style="color:#94A3B8; font-size: 12px; line-height: 1.7; margin: 10px 0 4px; text-align: left;">আপনি কি কোনো বিষয়ে <b style="color:#C4B5FD;">জানতে চান</b>? অ্যাডমিনের সাথে <b style="color:#C4B5FD;">কথা বলতে</b> চান? নাকি মুভির ব্যাপারে কোনো <b style="color:#C4B5FD;">সমস্যা</b> আছে? — নিচের যেকোনো অপশনে চাপ দিলেই সরাসরি অ্যাডমিনকে টেলিগ্রামে মেসেজ করে কথা বলতে পারবেন ✅</p>
                <div id="contactOptions"></div>
            </div>
        </div>

        <!-- 📋 পাবলিক রিকোয়েস্ট লিস্ট মোডাল (ফ্রেন্ড-স্টাইল): কে কী চেয়েছে, কতবার চাওয়া হয়েছে, কবে —
             সবাই দেখতে পারে; নিচে "+ নতুন মুভি রিকোয়েস্ট করুন" বাটন -->
        <!-- 🆕 মালিকের ১১শ রাউন্ড (স্ক্রিনশট-৬): প্রতি-কোয়ালিটি আনলক-মোডাল — নিজেদের বডি-স্টাইলে ইউনিক ডিজাইন:
             মনিটেক / ডাইরেক্ট-লিঙ্ক / বন্ধু-শেয়ার / কয়েন — কন্ডিশনাল অপশন (১-২ কোয়ালিটিতে অ্যাডস নেই, ৩+ তে আছে) -->
        <style>
            .q-opt { display:flex; align-items:center; justify-content:center; gap:8px; width:100%; padding:13px 14px; margin-top:10px; border:none; border-radius:14px; color:#fff; font-weight:800; font-size:14px; cursor:pointer; font-family:'Inter',sans-serif; transition:transform .15s ease, filter .15s ease; animation:qIn .3s ease both; }
            .q-opt:active { transform:scale(.97); filter:brightness(.92); }
            .q-opt[disabled] { opacity:.6; pointer-events:none; }
            .q-opt small { font-size:11px; font-weight:700; opacity:.92; }
            @keyframes qIn { from { opacity:0; transform:translateY(8px);} to { opacity:1; transform:translateY(0);} }
            /* 🆕 ১২শ রাউন্ড: টপ-পুলডাউন বার — "অ্যাড কাউন্ট N সফল!" মেসেজ উপর থেকে নেমে আসে (৩ সে পরে উঠে যায়) */
            .pulldown { position:fixed; top:-120px; left:50%; transform:translateX(-50%); width:min(92%,430px); z-index:9999;
                        background:#101a30; border:1px solid #2b3b5c; border-radius:16px; padding:13px 16px; font-weight:800;
                        font-size:13px; color:#fff; box-shadow:0 12px 34px rgba(0,0,0,.6); transition:top .4s cubic-bezier(.2,.9,.3,1.2);
                        text-align:center; line-height:1.55; }
            .pulldown.show { top:12px; }
            .pulldown.ok { border-color:rgba(16,185,129,.6); box-shadow:0 12px 34px rgba(16,185,129,.18); }
            .pulldown.info { border-color:rgba(34,211,238,.6); }
            /* 🆕 ২১শ রাউন্ড (মালিকের স্ক্রিনশট-১/৩/৫/৬ ফিক্স): ছোট টোস্ট + বড় সাকসেস-পপআপ।
               🛠 মূল-বাগ: showToast আর showPulldown — দুটো ফাংশনই মিনি-অ্যাপে **ডেফাইনই ছিল না**
               (ম্যানেজ-প্যানেলে ছিল) → ৩১ জায়গায় ReferenceError → অ্যাড শেষ হওয়ার পরও কয়েন যোগ
               দেখাত না, কয়েন দিয়ে আনলক করলেও তালা খুলত না ফাইলও যেত না, "অ্যাড কাউন্ট" ক্লিকেই
               বাড়ত কিন্তু অ্যাড খুলতই না। এখন দুটোই + ৩-সেকেন্ড অটো-ক্লোজ সাকসেস-পপআপ যোগ হলো। */
            .mb-toast { position:fixed; bottom:86px; left:50%; transform:translateX(-50%) translateY(20px); width:min(92%,400px);
                        z-index:9800; background:#101a30; border:1px solid #2b3b5c; border-radius:14px; padding:12px 16px;
                        font-weight:800; font-size:13px; color:#fff; text-align:center; line-height:1.5;
                        opacity:0; pointer-events:none; transition:opacity .3s ease, transform .3s ease;
                        box-shadow:0 12px 34px rgba(0,0,0,.6); }
            .mb-toast.show { opacity:1; transform:translateX(-50%) translateY(0); }
            .mb-toast.ok { border-color:rgba(16,185,129,.7); }
            .mb-toast.err { border-color:rgba(244,63,94,.7); }
            .mb-pulldown-el { }
            #adDonePopup { display:none; position:fixed; inset:0; z-index:9900; background:rgba(2,6,23,.9); backdrop-filter:blur(5px);
                           align-items:center; justify-content:center; padding:22px; }
            .adDoneCard { width:min(94%,400px); background:linear-gradient(160deg,#101a30,#0b1226); border:1px solid rgba(16,185,129,.65);
                          border-radius:20px; padding:26px 20px; text-align:center; color:#fff;
                          box-shadow:0 18px 50px rgba(16,185,129,.22); animation:adDoneIn .28s ease both; }
            .adDoneCard .adDoneIco { font-size:44px; line-height:1; margin-bottom:10px; }
            .adDoneCard .adDoneTxt { font-size:14.5px; font-weight:800; line-height:1.65; }
            .adDoneCard .adDoneBar { margin-top:14px; height:4px; border-radius:4px; background:rgba(148,163,184,.25); overflow:hidden; }
            .adDoneCard .adDoneBar i { display:block; height:100%; width:100%; background:linear-gradient(90deg,#10B981,#34D399); animation:adDoneBar 3s linear forwards; }
            @keyframes adDoneIn { from { opacity:0; transform:scale(.9);} to { opacity:1; transform:scale(1);} }
            @keyframes adDoneBar { from { width:100%; } to { width:0%; } }
        </style>
        <!-- 🆕 ২১শ রাউন্ড: টোস্ট + পুলডাউন-বার + সাকসেস-পপআপ — এলিমেন্ট তিনটা -->
        <div class="mb-toast" id="mbToast"></div>
        <div id="pulldown" class="pulldown"></div>
        <div id="adDonePopup">
            <div class="adDoneCard">
                <div class="adDoneIco" id="adDoneIco">🎉</div>
                <div class="adDoneTxt" id="adDoneTxt"></div>
                <div class="adDoneBar"><i></i></div>
            </div>
        </div>
        <div id="qUnlockModal" class="modal">
            <div class="modal-content" style="max-width:420px;">
                <button class="close-icon" onclick="closeModal('qUnlockModal')"><i class="fa-solid fa-xmark"></i></button>
                <div style="text-align:center; margin-bottom:4px;">
                    <div style="font-size:30px;">🔒</div>
                    <h2 style="color:#FBBF24; font-size:18px; margin:4px 0 2px;">আনলক করুন</h2>
                    <div id="qUnlockSub" style="font-size:12px; color:#94A3B8; font-weight:700;">—</div>
                </div>
                <div id="qUnlockOpts"></div>
                <div style="text-align:center; margin-top:10px;"><span onclick="closeModal('qUnlockModal')" style="font-size:12.5px; color:#64748b; font-weight:700; cursor:pointer;">বাতিল করুন</span></div>
            </div>
        </div>
        <!-- 🆕 স্ক্রিনশট-৩: ডাইরেক্ট-লিঙ্ক অ্যাড-গেটের নতুন ডিজাইন — ১০ সেকেন্ড আসল অ্যাড-পেজে থাকা বাধ্যতামূলক;
             আগে ফিরে এলে "আপনি X সেকেন্ড দেখেছেন" বার্তা + আবার দেখা — বাইপাস সম্পূর্ণ বন্ধ -->
        <div id="adGateModal" class="modal">
            <div class="modal-content" style="max-width:400px; text-align:center;">
                <div id="adGateBody">
                    <!-- 🆕 ১৬শ রাউন্ড: old-রিপোর adModal স্টাইল হুবহু — ⚠️ সতর্কতা! + orange-box -->
                    <div style="font-size:28px; margin-bottom:2px;">⚠️</div>
                    <h2 style="color:#FBBF24; font-size:17px; margin:2px 0 8px;">সতর্কতা!</h2>
                    <div style="background:#1a0f14; border:1px solid rgba(245,158,11,.5); border-radius:14px; padding:11px 14px; font-size:13px; color:#FCD34D; font-weight:800; margin-bottom:8px;">ডাউনলোড করতে হলে অবশ্যই বিজ্ঞাপন দেখুন!</div>
                    <div id="adGateMsg" style="font-size:12.5px; color:#94A3B8; line-height:1.55;">লিঙ্কে ক্লিক করে বিজ্ঞাপনটি দেখুন এবং কমপক্ষে <b>১০ সেকেন্ড</b> অ্যাড পেজে থাকুন — সময় শেষ না হয়ে ফিরে এলে আনলক অটোমেটিক প্রদান হবে না। ⚠️ সময়ের আগে ফিরে এলে আবার শুরু থেকে দেখতে হবে।</div>
                    <button id="adGateBtn" class="q-opt" style="background:linear-gradient(90deg,#0EA5E9,#22D3EE); margin-top:10px; display:none;" onclick="adGateBegin_()">বিজ্ঞাপন খুলুন</button>
                </div>
                <div style="text-align:center; margin-top:10px;"><span onclick="adGateAbort()" style="font-size:12.5px; color:#64748b; font-weight:700; cursor:pointer;">বাতিল করুন</span></div>
            </div>
        </div>
        <!-- 🆕 ১২শ রাউন্ড: থিম-ম্যাচ সতর্ক-মোডাল — ডাউনলোড/ওয়াচ গেটে ১০(৫) সেকেন্ডের আগে ফিরে এলে
             টেলিগ্রাম-alert-এর বদলে আমাদের নিজের সুন্দর ডিজাইন: ⏰ + লাল-বক্স মেসেজ + আবার-দেখা বাটন -->
        <!-- 🆕 ১৫শ রাউন্ড: আগের (রিপো) ফ্লো ফিরেছে — সতর্ক-বার্তা adModal/adGateModal-এই, আগে-ফেরার সতর্কতা টোস্টে -->

        <div id="reqListModal" class="modal">
            <div class="modal-content">
                <button class="close-icon" onclick="closeModal('reqListModal')"><i class="fa-solid fa-xmark"></i></button>
                <h2 style="color:#C4B5FD; font-size: 18px;"><i class="fa-solid fa-clipboard-list"></i> রিকোয়েস্ট লিস্ট</h2>
                <div style="font-size: 11.5px; color: #8B9BC4; margin: 6px 0 12px; line-height: 1.5;">সব ইউজারের চাওয়া মুভিগুলো এখানে দেখা যায় — যেটা যত বেশি বার চাওয়া হয়, আপলোডের তালিকায় সেটা তত আগে আসে! 👇</div>
                <div id="reqListItems" style="max-height: 46vh; overflow-y: auto; padding-right: 2px;"><div style="text-align:center; color:#64748b; padding: 24px;">লোড হচ্ছে...</div></div>
                <button class="rq-new-btn" onclick="closeModal('reqListModal'); openRequestModal()"><i class="fa-solid fa-plus"></i> + নতুন মুভি রিকোয়েস্ট করুন</button>
            </div>
        </div>

        <div id="ageModal" class="modal"><div class="modal-content age-box"><h2 style="color:#ef4444;">⚠️ বয়স সীমাবদ্ধতা</h2><p style="color:#cbd5e1; margin:15px 0;">আপনার বয়স কি ১৮ বছরের বেশি?</p><button class="age-btn age-yes" onclick="access18()">হ্যাঁ, আমি ১৮+</button><button class="age-btn age-no" onclick="closeModal('ageModal')">না</button></div></div>

        <!-- ✅ MOVIE DETAILS PAGE — মালিকের ১০ম রাউন্ড (স্ক্রিনশট-৩~৭): রেফারেন্স অ্যাপের লেআউট, আমাদের স্টাইলে —
             পোস্টারের উপরেই ফিরে-যান/Save/শেয়ার (রিয়েল SVG শেয়ার-আইকন) → ক্যাটাগরি-ফোল্ডার-চিপ → টাইটেল →
             ভিউ + কোয়ালিটি-কাউন্ট → সাউন্ড-সমাধান বক্স → আনলক-জোন (৪ অ্যাড/৩০ কয়েন) → ডাউনলোড সেকশন
             (আগে পপ-আপে ছিল — এখন পেজেই শিফট হয়ে এসেছে: কোয়ালিটি + সিরিজ-পেজিনেশন + ⇅ ক্রম) →
             শেয়ার-ব্যানার → AI গল্প-রিভিউ (বাংলা/English)। আগের Like/স্ট্যাট/পোল সরানো হয়েছে (মালিক: "সব বাদ") -->
        <div id="tabDetails" class="page-section">
            <div class="details-body">
                <div style="position:relative;">
                    <img id="detailImg" class="detail-img-full" src="" alt="poster">
                    <div class="poster-overlay-actions">
                        <button class="pov-btn pov-back" onclick="closeDetails()"><svg viewBox="0 0 24 24" width="13" height="13" fill="none" stroke="currentColor" stroke-width="2.6" stroke-linecap="round" stroke-linejoin="round"><path d="M19 12H5"/><path d="M12 19l-7-7 7-7"/></svg> ফিরে যান</button>
                        <div style="display:flex; gap:8px;">
                            <button id="povSaveBtn" class="pov-btn pov-save" onclick="toggleSaved()"><svg viewBox="0 0 24 24" width="13" height="13" fill="currentColor"><path d="M12 21s-7.5-4.7-10-9.3C.4 8.2 2.4 4.5 6 4.5c2.2 0 3.7 1.2 6 3.4 2.3-2.2 3.8-3.4 6-3.4 3.6 0 5.6 3.7 4 7.2C19.5 16.3 12 21 12 21z"/></svg> <span id="povSaveTxt">Save</span></button>
                            <button class="pov-btn pov-share" onclick="shareMovie()"><svg viewBox="0 0 24 24" width="13" height="13" fill="currentColor"><path d="M14 9V5l7 7-7 7v-4.1c-5 0-8.5 1.6-11 5.1 1-5 4-10 11-11z"/></svg> শেয়ার</button>
                        </div>
                    </div>
                </div>
                <div class="detail-chip-row" id="detailFolderChip"></div>
                <h2 id="detailTitle" class="detail-title"></h2>
                <div id="detailViewsLine" class="detail-views-line"></div>

                <!-- 🔇 সাউন্ড-সমাধান বক্স (মালিকের ১০ম রাউন্ড): মুভিতে সরাসরি সাউন্ড না আসলে VLC/MX প্লেয়ারের সমাধান -->
                <button class="sound-help-box" onclick="openSoundHelp()">
                    <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="color:#f87171; flex-shrink:0;"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5" fill="currentColor" stroke="none"/><line x1="23" y1="9" x2="17" y2="15"/><line x1="17" y1="9" x2="23" y2="15"/></svg>
                    <span>মুভিতে সরাসরি সাউন্ড আসছে না? <b>সমাধান দেখুন</b></span>
                    <svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" style="color:#FBBF24;"><path d="M5 12h14"/><path d="M12 5l7 7-7 7"/></svg>
                </button>

                <!-- 🔓 আনলক-জোন: ৪টা অ্যাড দেখে / ৩০ কয়েন দিয়ে / VIP — সব কোয়ালিটি আনলক (সার্ভার-state দিয়ে render) -->
                <div id="unlockZone"></div>

                <!-- ⬇ ডাউনলোড সেকশন — আগে পপ-আপ মোডালে ছিল, মালিকের নির্দেশে পেজেই শিফট:
                     কোয়ালিটি-বাটন + সিরিজ পেজিনেশন + ⇅ Oldest/Newest — সব renderSeriesPage এখানেই লেখে -->
                <div class="dl-sec-head"><svg viewBox="0 0 24 24" width="17" height="17" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round" style="color:#38bdf8;"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"/><polyline points="7 10 12 15 17 10"/><line x1="12" y1="15" x2="12" y2="3"/></svg> Download Links</div>
                <div id="fileButtonsContainer"></div>
                <div style="text-align:center; margin: 12px 0 8px 0;">
                    <!-- 🧠 CPM: renderDetailsPage-এই ব্যানারগুলো মাউন্ট হয় — লুকানো স্লটে মৃত ইম্প্রেশন জমবে না -->
                    <div id="dlBannerNormal" style="display:none;"></div>
                    <div id="dlBannerAdult" style="display:none;"></div>
                </div>
                <div id="dlSquareSlot" style="display:flex; justify-content:center; margin-bottom:8px;"></div>
                <div id="dlSponsorSlot"></div>

                <!-- 🔥 শেয়ার-ব্যানার (রেফারেন্সের "শেয়ার পোস্টার কাট নিন"-এর আমাদের ইউনিক ভার্সন) -->
                <button class="share-poster-banner" onclick="shareMovie()">
                    <svg viewBox="0 0 24 24" width="16" height="16" fill="currentColor" style="color:#34D399;"><path d="M14 9V5l7 7-7 7v-4.1c-5 0-8.5 1.6-11 5.1 1-5 4-10 11-11z"/></svg>
                    <span>পোস্টারটা বন্ধুদের ফরওয়ার্ড করুন — সবাই মিলে দেখুন!</span>
                </button>

                <!-- 💰 ব্যানার অ্যাড: সাধারণ মুভিতে 320x50 ছোট ব্যানার, ১৮+ মুভিতে অ্যাডাল্ট ব্যানার -->
                <div id="detailBannerNormal" style="display:none; text-align:center; margin: 0 auto 12px auto;"></div>
                <div id="detailBannerAdult" style="display:none; text-align:center; margin: 0 auto 12px auto;"></div>

                <!-- 📖 AI গল্প-রিভিউ (মালিকের ১০ম রাউন্ড, স্ক্রিনশট-৭): "গল্পটা কেমন?" — দেখুনে ক্লিক করলে
                     সংক্ষেপে গল্প দেখাবে; 🇧🇩 বাংলা / 🇬🇧 English টগল করা যায় (সার্ভারে ক্যাশ — একবারই জেনারেট) -->
                <div class="ai-story-box" id="aiStoryBox">
                    <div class="ai-story-head">
                        <span class="ai-story-title"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" style="color:#C4B5FD;"><path d="M2 3h6a4 4 0 0 1 4 4v14a3 3 0 0 0-3-3H2z"/><path d="M22 3h-6a4 4 0 0 0-4 4v14a3 3 0 0 1 3-3h7z"/></svg> গল্পটা কেমন? <em>(TMDB সামারি — 🇧🇩+🇬🇧)</em></span>
                        <span style="display:inline-flex; gap:6px;">
                            <button id="aiStoryLangBtn" class="ai-story-btn" style="background:linear-gradient(135deg,#0EA5E9,#6366F1); display:none;" onclick="aiStoryToggleLang()">🌐 English</button>
                            <button id="aiStoryBtn" class="ai-story-btn" onclick="toggleAiStory()">✨ দেখুন</button>
                        </span>
                    </div>
                    <div class="ai-story-body" id="aiStoryBody" style="display:none;"></div>
                </div>
            </div>
        </div>

        <!-- 🎯 "ফাইলটি প্রস্তুত" মেসেজ — Watch Now (ব্রডকাস্ট/লগ পোস্ট) চাপলে নতুন-পুরাতন সব ইউজারই এটা দেখবে.
             প্রথম Watch Now ক্লিকে অ্যাক্টিভ স্পন্সর লিংক খোলে (ইনকাম), ফিরে এসে আবার চাপলে ফাইলের পেজে যায়. ক্লোজ বাটন দিয়ে বের হওয়া যায়. -->
        <div id="fileGateModal" class="modal">
            <div class="modal-content" style="text-align: center;">
                <button class="close-icon" onclick="closeModal('fileGateModal'); dlResetGate();"><i class="fa-solid fa-xmark"></i></button>
                <div class="ad-icon">🎉</div>
                <h2 class="ad-title">ফাইলটি প্রস্তুত!</h2>
                <div class="ad-box-black">✨ সুখবর! আপনি এই ফাইলটি পাচ্ছেন: <b id="gateMovieTitle"></b><br><br>নিচের <b>Watch Now</b> বাটনে ক্লিক করে ফাইলটি দেখুন।</div>
                <button class="ad-action-btn btn-ad-open" id="gateWatchBtn" onclick="gateNextStep()">🎬 Watch Now</button>
                <button class="ad-action-btn" style="background:#334155; color:#fff;" onclick="closeModal('fileGateModal'); dlResetGate();">❌ বন্ধ করুন</button>
                <p style="color:#64748b; font-size:12px; margin-top:8px;">✨ প্রতিদিন নতুন মুভি আপডেট পেতে চ্যানেলে জয়েন করুন।</p>
            </div>
        </div>

        <div id="adModal" class="modal">
            <div class="modal-content ad-box">
                <div class="ad-glowbar"></div>
                <div class="ad-icon">⚠️</div>
                <h2 class="ad-title">সতর্কতা!</h2>
                <div class="ad-box-orange">ডাউনলোড করতে হলে অবশ্যই বিজ্ঞাপন দেখুন!</div>
                <div class="ad-box-black"><span id="adStepText">লিংকে ক্লিক করে বিজ্ঞাপনটি দেখুন এবং কমপক্ষে <b>১০ সেকেন্ড</b> অ্যাড পেজে থাকুন — সময় শেষে অ্যাপে ফিরে এলেই ফাইলটি অটোমেটিক পাঠানো হবে!</span></div>
                <button class="ad-action-btn btn-ad-open" id="adClickBtn" onclick="openAdLink()">বিজ্ঞাপন খুলুন</button>
                <!-- 🚫 মালিকের নতুন নির্দেশ: "✅ অ্যাড দেখে ফিরে এসেছি" যাচাই-বাটন আর নেই — ১০ সেকেন্ড শেষ হয়ে
                     অ্যাপে ফিরতেই অটোমেটিক "Sending File..." + ফাইল ডেলিভারি (কোনো বাটন-চাপ লাগবে না) -->
                <button class="ad-back-btn" onclick="adGateBackUI()"><i class="fa-solid fa-arrow-left"></i> ব্যাক — ডাউনলোড লিংকে ফিরুন</button>
                <p style="color:#64748b; font-size:12px; margin-top:5px;">💎 VIP হলে কোনো অ্যাড দেখতে হবে না — Profile ট্যাব থেকে VIP নিন!</p>
                <!-- 🧠 CPM: অ্যাড-গেট মোডাল খোলার মুহূর্তে JS দিয়ে ব্যানার মাউন্ট হয় (handleFileClick)।
                     পেজ-লোডে লুকানো মোডালে ব্যানার লোড হলে ইউজার কিছু না দেখেই "মৃত" ইম্প্রেশন জমে —
                     বিজ্ঞাপনদাতা বিড কমিয়ে দেয়, CPM পড়ে যায়। -->
                <div id="adModalAdSlot" style="display:flex; justify-content:center; margin-top:5px;"></div>
            </div>
        </div>

        <!-- 🔇 সাউন্ড-সমাধান মোডাল (মালিকের ১০ম রাউন্ড, স্ক্রিনশট-৫): রেফারেন্সের আইডিয়া, আমাদের ইউনিক স্টাইল —
             রিয়েল VLC/MX লোগো (ইনলাইন SVG) + আসল Play Store লিঙ্ক (মালিকের দেওয়া) -->
        <div id="soundHelpModal" class="modal">
            <div class="modal-content" style="max-width: 420px;">
                <button class="close-icon" onclick="closeModal('soundHelpModal')"><i class="fa-solid fa-xmark"></i></button>
                <div class="sh-title"><svg viewBox="0 0 24 24" width="20" height="20" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" style="color:#f87171;"><polygon points="11 5 6 9 2 9 2 15 6 15 11 19 11 5" fill="currentColor" stroke="none"/><line x1="23" y1="9" x2="17" y2="15"/><line x1="17" y1="9" x2="23" y2="15"/></svg> সাউন্ড না আসার সমাধান</div>
                <div class="sh-warn">⚠️ অনেক হাই-কোয়ালিটি (HD / Dual Audio / MKV) ফাইল টেলিগ্রামের ভেতরের প্লেয়ারে খুললে সরাসরি সাউন্ড পেতা যায় না — এটা টেলিগ্রামের নিয়ম, ফাইলের সমস্যা নয়।</div>
                <div class="sh-steps">
                    <div class="sh-step-title">✅ ১০০% সমাধান (মাত্র ২ ধাপ):</div>
                    <div class="sh-step"><b class="sh-num">১</b> ফাইলটা টেলিগ্রাম থেকে সম্পূর্ণ <b>Download / Save to Downloads</b> করুন</div>
                    <div class="sh-step"><b class="sh-num">২</b> এরপর <b>VLC</b> অথবা <b>MX Player</b> দিয়ে খুলুন — ১০০% ক্লিয়ার সাউন্ড পাবেন, ভলিউমও বাড়াতে পারবেন!</div>
                </div>
                <div class="sh-btns">
                    <a class="sh-btn sh-vlc" href="https://play.google.com/store/apps/details?id=org.videolan.vlc" target="_blank" rel="noopener">
                        <svg viewBox="0 0 24 24" width="18" height="18" fill="currentColor"><path d="M11.1 2.2c.5-1 1.3-1 1.8 0l1.9 3.9c.2.4.2.9 0 1.3l-1.5 3.1c-.5 1.1-.5 2 0 3.1l1.7 3.4c-2 .8-4 .8-6 0l1.7-3.4c.5-1.1.5-2 0-3.1L9.2 7.4c-.2-.4-.2-.9 0-1.3l1.9-3.9z"/><path d="M12 13.6c-3.3 0-6.5 1.4-7.8 3.6-.7 1.2-.8 2.6-.3 4 .1.5.6.8 1.1.8h14c.5 0 1-.3 1.1-.8.5-1.4.4-2.8-.3-4-1.3-2.2-4.5-3.6-7.8-3.6z"/></svg>
                        VLC Player নিন
                    </a>
                    <a class="sh-btn sh-mx" href="https://play.google.com/store/apps/details?id=com.mxtech.videoplayer.ad" target="_blank" rel="noopener">
                        <svg viewBox="0 0 24 24" width="18" height="18" fill="currentColor"><circle cx="12" cy="12" r="10"/><path d="M10 8.5v7l6-3.5-6-3.5z" fill="#0B1220"/></svg>
                        MX Player নিন
                    </a>
                </div>
                <div class="sh-note">🎧 হেডফোন লাগালে সাউন্ড আরও ভালো শুনবেন — দুই প্লেয়ারই ফ্রি!</div>
            </div>
        </div>

        <!-- 📡 সেন্ডিং স্ক্রিন (মালিকের দেওয়া স্ক্রিনশট অনুযায়ী): অ্যাডের ১০ সেকেন্ড শেষ হলে / ডাউনলোড চাপলে
             আগে এই "Sending File..." স্ক্রিনটা আসবে — তারপর বট অটোমেটিক রিডাইরেক্ট করে ইউজারকে বট-চ্যাটে নিয়ে যাবে,
             ফাইল আগেই বট-ইনবক্সে পৌঁছে যায়। এখানে কোনো START-টেক্সট বা ওয়েলকাম আর দেখানো হয় না। -->
        <div id="sendingOverlay">
            <div class="sending-spinner"></div>
            <div id="sendingTitle" class="sending-title">Sending File...</div>
            <div id="sendingSub" class="sending-sub">Please wait, video is going to your bot inbox!</div>
            <button id="sendingOpenBtn" class="sending-open-btn" onclick="openBotForFile()"><i class="fa-solid fa-robot"></i> 🤖 Open Bot</button>
        </div>

        <!-- 🎯 নতুন ইউজার মোডাল: বটকে এখনো START করেননি, তাই টেলিগ্রামের নিয়মে বট নিজে থেকে ফাইল পাঠাতে পারে না —
             "বটে যান" চেপে একবার START করলেই অ্যাড দেখা ফাইলটি সাইলেন্টলি ডেলিভারি হয়ে যাবে (কোনো ওয়েলকাম/লেখা আসবে না) -->
        <div id="newUserModal" class="modal">
            <div class="modal-content" style="text-align: center; padding-top: 40px;">
                <i class="fa-solid fa-circle-check" style="font-size:70px; color:#4ade80; margin-bottom:20px;"></i>
                <h2>🎉 সাকসেসফুল!</h2>
                <p style="color:#94a3b8; margin-top:10px;">আপনার ফাইল প্রস্তুত! নিচের <b>বটে যান</b> বাটনে ক্লিক করে বট চ্যাট খুলুন, তারপর <b>START</b> চাপুন — ফাইলটি সাথে সাথেই আপনার বট-ইনবক্সে চলে আসবে।</p>
                <a id="newUserBotLink" href="#" class="join-channel-btn" style="background: linear-gradient(45deg, #ff416c, #ff4b2b);" onclick="event.preventDefault(); openBotDeep(this.href);">🤖 বটে যান</a>
                <p style="color:#64748b; font-size:12px; margin-top:8px;">⚠️ অবশ্যই START চাপবেন — START চাপলেই ফাইলটা একা একা চলে আসবে, কোনো লেখা আসবে না!</p>
            </div>
        </div>

        <script>
            // Live Active Ping
            try {
                const tgPingUser = window.Telegram?.WebApp?.initDataUnsafe?.user;
                if (tgPingUser && tgPingUser.id) {
                    fetch('/api/user/ping', {
                        method: 'POST',
                        headers: {'Content-Type': 'application/json'},
                        body: JSON.stringify({user_id: tgPingUser.id})
                    });
                    setInterval(() => {
                        fetch('/api/user/ping', {
                            method: 'POST',
                            headers: {'Content-Type': 'application/json'},
                            body: JSON.stringify({user_id: tgPingUser.id})
                        });
                    }, 480000);  // 💰 ৩০ সে → ৮ মিনিট: পিং-রেসপন্স ব্যান্ডউইথ বছরে কয়েক MB-এ নামল
                }
            } catch(e) {}

            let tg = window.Telegram.WebApp; tg.expand();
            const DIRECT_LINKS = __DL_JSON__; const ADULT_DIRECT_LINKS = __ADL_JSON__; const INIT_DATA = tg.initData || "";
            const BOT_USERNAME = "__BOT_USERNAME__";
            /* ═══ 🆕 ২১শ রাউন্ড (মালিকের স্ক্রিনশট-১/৩/৫/৬-এর সব বাগের মূল-ফিক্স) ═══
               ছোট টোস্ট, উপর-থেকে-নামা বার্তা-বার, ৩-সেকেন্ড অটো-ক্লোজ সাকসেস-পপআপ —
               আগে এই ফাংশনগুলো মিনি-অ্যাপে ডেফাইন ছিলই না → অ্যাড শেষ হওয়ার পর কয়েন/আনলক/
               ফাইল/পরের-অ্যাড — সব ফ্লো ReferenceError-এ মাঝপথে মরে যেত। এখন সব কাজ করবে। */
            let __mbToastT = null;
            function showToast(msg, ok) {
                try {
                    const t = document.getElementById('mbToast');
                    if (!t) { try { tg.showAlert(String(msg).replace(/<[^>]*>/g, '')); } catch(e2) {} return; }
                    t.innerHTML = msg; t.className = 'mb-toast show ' + (ok ? 'ok' : 'err');
                    if (__mbToastT) clearTimeout(__mbToastT);
                    __mbToastT = setTimeout(function() { t.classList.remove('show'); }, 2600);
                } catch(e) { try { console.log(msg); } catch(e2) {} }
            }
            let __mbPulldownT = null;
            function showPulldown(msg, kind) {
                try {
                    const el = document.getElementById('pulldown');
                    if (!el) { showToast(msg, kind === 'ok'); return; }
                    el.innerHTML = msg; el.className = 'pulldown show ' + (kind || 'info');
                    if (__mbPulldownT) clearTimeout(__mbPulldownT);
                    __mbPulldownT = setTimeout(function() { el.classList.remove('show'); }, 3400);
                } catch(e) { try { console.log(msg); } catch(e2) {} }
            }
            /* 🎉 সাকসেস-পপআপ (মালিকের হুকুম): অ্যাড দেখা সফল / কয়েন পেল / কোয়ালিটি আনলক /
               সব-আনলক — বড় পপআপ, ~৩ সেকেন্ড থেকে **নিজে নিজেই বন্ধ** হয়; cb দিলে বন্ধ হওয়ার
               পরেই cb চলবে (যেমন: পরের অ্যাড নিয়ে আসা)। */
            let __adDoneT = null; let __adDoneCb = null;
            function showAdDonePopup(msg, cb, ms, ico) {
                try {
                    const ov = document.getElementById('adDonePopup');
                    if (!ov) { try { tg.showAlert(String(msg).replace(/<[^>]*>/g, '')); } catch(e2) {} if (cb) { try { cb(); } catch(e3) {} } return; }
                    document.getElementById('adDoneTxt').innerHTML = msg;
                    document.getElementById('adDoneIco').innerText = ico || '🎉';
                    ov.style.display = 'flex';
                    if (__adDoneT) clearTimeout(__adDoneT);
                    __adDoneCb = cb || null;
                    __adDoneT = setTimeout(function() { hideAdDonePopup(); }, ms || 3000);
                } catch(e) { if (cb) { try { cb(); } catch(e2) {} } }
            }
            function hideAdDonePopup() {
                try {
                    const ov = document.getElementById('adDonePopup');
                    if (ov) ov.style.display = 'none';
                } catch(e) {}
                if (__adDoneT) { clearTimeout(__adDoneT); __adDoneT = null; }
                const _cb = __adDoneCb; __adDoneCb = null;
                if (_cb) { try { _cb(); } catch(e) {} }
            }
            /* 💰 ফিডের ভেতরে iframe আকারে বসানো ব্যানার কনফিগ (innerHTML দিলে <script> চলে না, তাই srcdoc iframe ব্যবহার) */
            const AD_300_CONF = __AD300_CONF__;
            const AD_320_CONF = __AD320_CONF__;
            const AD_ADULT_CONF = __ADULT_CONF__;
            const AD_320_ADULT_CONF = __AD320_ADULT_CONF__;
            /* ✅ ডিটেইলস পেজ + এনগেজমেন্ট স্টেট */
            let activeDetailMovie = null; let pollState = {counts: {}, total: 0, percent: 0, user_vote: null};
            let detailStats = {likes:0, downloads:0, votes:0, shares:0};
            let favMovies = []; let savedMovies = [];
            let uid = tg.initDataUnsafe && tg.initDataUnsafe.user ? tg.initDataUnsafe.user.id : 0; 
            let isUserVip = false; 
            let isAdmin = false; // Admin Variable
            let activeCat = "Home"; let userFavs = []; let active18Btn = null; let activeFileId = null; let activeIsAdult = false; let adStartTime = 0; let currentViewMovies = [];
            // 🔙 ডিটেইলস খোলার আগের ট্যাব + স্ক্রল পজিশন — ব্যাক করলে সেখানেই ফেরা যাবে
            let detailsReturnTab = 'home'; let detailsReturnScroll = 0;
            let adRound = 0; let adCountdownTimer = null; let adSettings = {ad_count: 1, ad_wait: 10, series_per_page: 10, series_default_order: 'old', combo_position: 'bottom', auto_flip_on_new: true, active_link: '', active_adult_link: ''}; let adAwayMs = 0; let adAwayStart = null; let adWasHidden = false;
            /* 🆕 ১৭শ রাউন্ড: old-adModal গেট কোন কাজে চলছে — 'file' = old-রিপোর হুবহু ফাইল-ডেলিভারি;
               'file_q' = প্রতি-কোয়ালিটি আনলক-সেভ + ফাইল; 'unlock_count' = "৪ অ্যাড দেখে সব আনলক"-কাউন্ট;
               'adcoin' = বিজ্ঞাপন দেখে কয়েন — ভেরিফাই শেষে এই অনুযায়ী অ্যাকশন (old-সেম মোডাল/টাইমিং) */
            let adGatePurpose = 'file';
            // 📡 অটো-সেন্ড ফ্লো গার্ড: ১০ সেকেন্ড শেষ + অ্যাপে ফিরতেই একবারই "Sending File..." ট্রিগার হবে (ডাবল-ট্রিগার আটকায়)
            let adAutoTriggered = false;
            // 🛡️ সার্ভার-সাইড গেট স্টেট: লিংক সার্ভার দেয় (/api/ad/start), সময় সার্ভারই যাচাই করে (/api/ad/verify)
            // — PC/DevTools থেকে টাইমার বদলালেও সার্ভারের হিসাব বদলায় না
            let currentGateId = null; let gateOpening = false; let lastGateLink = '';
            // 🎛️ অ্যাডমিন প্যানেলের ব্যানার-টগল (ডিফল্ট ON — প্যানেল থেকে OFF করলে সব ব্যানার স্লট বন্ধ)
            let AD_BANNERS_ON = false;  // 🚫 মালিকের ১২শ রাউন্ড: ব্যানার-অ্যাড সম্পূর্ণ বাদ — ওয়েবসাইটে কোনো ব্যানার দেখাবে না
            let homeCurrentPage = 1;
            let searchCurrentPage = 1;
            let trendingMovies = [];

            // 📳 ভাইব্রেশন হেল্পার (মালিকের চূড়ান্ত নির্দেশ): প্রতিটা কল = ঠিক **একবার** ঝাঁকুনি — আগের ৩-ধাক্কার
            // প্যাটার্ন [320,140,320,140,520] পুরোপুরি বাদ। ঝাঁকুনি হবে শুধুমাত্র টাইমার শেষের মুহূর্তে
            // (ইউজার অ্যাড পেজে থাকা অবস্থায়), ফিরে এলে/ফাইল ডেলিভারির সময় আর কোনো ভাইব্রেট নেই।
            // navigator.vibrate + Telegram HapticFeedback দুটোই ট্রাই হয় — সব অ্যান্ড্রয়েড/আইফোনে একবারই কাঁপবে।
            function mbVibrate(kind) {
                try { if (navigator.vibrate) navigator.vibrate(kind === 'success' ? 450 : (kind === 'warn' ? 150 : 110)); } catch(e) {}
                try {
                    if (!tg.HapticFeedback) return;
                    if ((kind === 'success' || kind === 'warn') && tg.HapticFeedback.notificationOccurred) tg.HapticFeedback.notificationOccurred(kind === 'success' ? 'success' : 'warning');
                    else if (tg.HapticFeedback.impactOccurred) tg.HapticFeedback.impactOccurred('medium');
                } catch(e) {}
            } 

            setTimeout(function() { document.getElementById('welcomeScreen').classList.add('hide'); }, 2500);
            if(tg.initDataUnsafe && tg.initDataUnsafe.user) { document.getElementById('profileName').innerText = tg.initDataUnsafe.user.first_name; }
            
            async function fetchUserInfo() { 
                try { 
                    const res = await fetch('/api/user/' + uid); 
                    const data = await res.json(); 
                    isUserVip = data.vip; 
                    isAdmin = data.is_admin || false; // Set Admin Status
                } catch(e) {} 
            }
            
            // 💰 টপ অ্যাড বার: শুধু হোম ট্যাব অ্যাক্টিভ থাকলে দেখাবে; header-এর উচ্চতা মেপে তার নিচে বসে,
            // হোম কনটেন্টে padding-top দিয়ে যাতে অ্যাড বার কোনো কার্ড ঢেকে না দেয়
            function updateTopAdBar() {
                let bar = document.getElementById('topAdBar'); if (!bar) return;
                /* 🛠 ফিক্স: ব্যানার-টগল OFF থাকলে খালি কালো স্ট্রিপ দেখাবে না — বার পুরোপুরি লুকাবে */
                if (AD_BANNERS_ON === false) { bar.classList.remove('show'); let homeSec = document.getElementById('tabHome'); if (homeSec) homeSec.style.paddingTop = ''; return; }
                let header = document.querySelector('header');
                if (header) bar.style.top = header.offsetHeight + 'px';
                let active = document.querySelector('.page-section.active');
                let show = !!active && active.id === 'tabHome';
                bar.classList.toggle('show', show);
                let homeSec = document.getElementById('tabHome');
                if (homeSec && header) homeSec.style.paddingTop = show ? (header.offsetHeight + bar.offsetHeight + 8) + 'px' : '';
            }
            window.addEventListener('resize', updateTopAdBar);
            function switchTab(tabName, btnEl, opts) {
                opts = opts || {};
                document.querySelectorAll('.page-section').forEach(function(el) { el.classList.remove('active'); });
                document.querySelectorAll('.nav-item').forEach(function(el) { el.classList.remove('active'); });
                // 🔙 noReload: ব্যাক করে ফেরার সময় হোম ফিড আবার লোড/রিসেট হবে না — আগের অবস্থাই থাকবে
                if(tabName === 'home' && !opts.noReload) { activeCat = 'Home'; homeCurrentPage = 1; document.querySelectorAll('.cat-chip').forEach(function(el) { el.classList.remove('active'); }); var fc = document.querySelector('.cat-chip'); if(fc) fc.classList.add('active'); applyCatMode(); }
                document.getElementById('tab' + tabName.charAt(0).toUpperCase() + tabName.slice(1)).classList.add('active');
                if(btnEl) btnEl.classList.add('active');
                if(tabName === 'home' && !opts.noReload) loadHomeMovies(1);
                if(tabName === 'fav' && !opts.noReload) loadFavorites();
                updateTopAdBar();
                if (!opts.noScrollTop) window.scrollTo({top:0, behavior:'smooth'});
            }
            /* 🏷️ ক্যাটাগরির বাংলা নাম + আইকন — ক্যাটাগরি ক্লিক করলে "Recently Added" হেডার বদলে এই নাম দেখাবে */
            const CAT_BN_LABEL = {
                'Home':          ['fa-clock', 'Recently Added'],
                'Bangla':        ['fa-clapperboard', '🇧🇩 বাংলা মুভি'],
                'Bangla Dubbed': ['fa-clapperboard', '🇧🇩 বাংলা ডাবড মুভি'],
                'Hindi Dubbed':  ['fa-clapperboard', '🇮🇳 হিন্দি ডাবড মুভি'],
                'English':       ['fa-clapperboard', '🌐 English মুভি'],
                'Web Series':    ['fa-tv', '📺 ওয়েব সিরিজ'],
                'K-Drama':       ['fa-tv', '🇰🇷 কে-ড্রামা'],
                'Anime':         ['fa-dragon', '🇯🇵 অ্যানিমে'],
                'Horror':        ['fa-ghost', '👻 হরর মুভি'],
                'Adult Content': ['fa-triangle-exclamation', '🔞 ১৮+ কনটেন্ট'],
            };
            /* 🎯 ক্যাটাগরি অটো-জাম্প (মালিকের নির্দেশ): BANGLA/HINDI চিপে ক্লিক করলেই ২৪ ঘণ্টা/আজকের পোস্ট/পিন/ব্যানার
               সব লুকিয়ে যাবে, "Recently Added" হেডার বদলে ক্যাটাগরির নাম (যেমন "বাংলা মুভি") বসবে আর নিচে সরাসরি সেই ক্যাটাগরির মুভিগুলো দেখাবে।
               HOME চিপে ক্লিক করলে আগের মতো সব সেকশনসহ পুরো হোম-ফিড ফিরে আসবে। */
            function applyCatMode() {
                const isHome = (activeCat === 'Home');
                const ex = document.getElementById('homeFeedExtras');
                if (ex) ex.style.display = isHome ? 'block' : 'none';
                const info = CAT_BN_LABEL[activeCat] || CAT_BN_LABEL['Home'];
                const ic = document.getElementById('recentlyHeaderIcon');
                const tx = document.getElementById('recentlyHeaderText');
                if (ic) ic.className = 'fa-solid ' + info[0];
                if (tx) tx.textContent = info[1];
            }
            function filterCat(cat, btnEl) {
                activeCat = cat; homeCurrentPage = 1;
                document.querySelectorAll('.cat-chip').forEach(function(el) { el.classList.remove('active'); });
                if (btnEl) btnEl.classList.add('active');
                applyCatMode();
                loadHomeMovies(1);
                /* 🎯 অটো-জাম্প: ক্যাটাগরির লিস্টে চোখ সরাসরি যাবে — নিচে স্ক্রল করতে হবে না; HOME-এ ফিরলে টপে */
                setTimeout(function() {
                    if (cat !== 'Home') {
                        const anchor = document.getElementById('recentlyHeaderText');
                        if (anchor && anchor.scrollIntoView) anchor.scrollIntoView({ behavior: 'smooth', block: 'start' });
                    } else { window.scrollTo({ top: 0, behavior: 'smooth' }); }
                }, 150);
            }
            
            function verify18(btnEl) { active18Btn = btnEl; if(localStorage.getItem('isAdult')) { if(btnEl) filterCat('Adult Content', btnEl); } else { document.getElementById('ageModal').style.display = 'flex'; } }
            // 🔞 "হ্যাঁ, আমি ১৮+" চাপলে: ভেরিফাই সেভ → হোম + সার্চ (সার্চ লেখা থাকলে) + ফেভরিট — সব লিস্ট রিফ্রেশ,
            // তাই যেসব অ্যাডাল্ট কার্ড ব্লার ছিল সেগুলো সাথে সাথেই স্বাভাবিক দেখা যাবে (ADULT CONTENT চিপে ক্লিক করা হলে সেই ক্যাটাগরিই খুলবে)
            function access18() { localStorage.setItem('isAdult', 'true'); closeModal('ageModal');
                if(active18Btn) { filterCat('Adult Content', active18Btn); } else { loadHomeMovies(1); }
                try { const sVal = document.getElementById('searchInputMain').value.trim(); if (sVal) searchMovies(1); } catch(e) {}
                loadFavorites(); }
            
            function closeModal(id) { document.getElementById(id).style.display = 'none'; }
            function toggleOledMode() { document.body.classList.toggle('oled-mode'); let sEl = document.getElementById('darkModeStatus'); if(document.body.classList.contains('oled-mode')) { sEl.innerText = 'ON'; localStorage.setItem('oledMode', 'true'); } else { sEl.innerText = 'OFF'; localStorage.setItem('oledMode', 'false'); } }
            if(localStorage.getItem('oledMode') === 'true') { document.body.classList.add('oled-mode'); document.getElementById('darkModeStatus').innerText = 'ON'; }
            
            // ✅ TRENDING SLIDER LOAD FUNCTION
            async function loadTrending() {
                try {
                    const res = await fetch('/api/movies/trending');
                    const movies = await res.json();
                    trendingMovies = movies;
                    const container = document.getElementById('trendingSlider');
                    
                    if (movies.length === 0) {
                        document.querySelector('.trending-section-wrapper').style.display = 'none';
                        return;
                    }

                    container.innerHTML = movies.map((m, index) => {
                        const badgeHtml = m.categories && m.categories.includes('Adult Content')
                            ? '<div class="mini-18">18+</div>'
                            : '';

                        const imgUrl = `/api/image/${m.photo_id}`;
                        const rank = index + 1;
                        /* 🆕 ১৮শ রাউন্ড (মালিকের হুকুম): ট্রেন্ডিং পোস্টার-কার্ডেও হোম-পেজের মতো **সব কোয়ালিটি
                           + এপিসোড-রেঞ্জ পিল** — qualityPillsFrom ফাইল-কোয়ালিটিগুলো থেকেই "EP 129-140 •
                           480p • 720p • 1080p" তৈরি করে (trending-এন্ডপয়েন্ট ডিডুপ-মার্জে সব ফাইল এক কার্ডে) */
                        const tpills = qualityPillsFrom((m.files || []).map(function(f) { return f.quality; }), m.quality);

                        return `
                        <div class="mini-card" onclick="openTrendingDetail(${index})">
                            <img src="${imgUrl}" loading="lazy" alt="${m.title}">
                            ${badgeHtml}
                            ${isNewUpload(m) ? '<div class="mini-new">NEW</div>' : ''}
                            <div class="mini-rank">#${rank}</div>
                            <div class="mini-title">${m.title}</div>
                            ${tpills ? `<div class="mini-pills"><i class="fa-solid fa-film"></i> ${tpills}</div>` : ''}
                            <div class="mini-meta">👁 ${m.views || 0}${timeAgo(m.created_at) ? ' • ' + timeAgo(m.created_at) : ''}</div>
                        </div>
                        `;
                    }).join('');

                    startAutoSlider('trendingSlider');
                    
                } catch (error) {
                    console.error("Trending Error:", error);
                    document.querySelector('.trending-section-wrapper').style.display = 'none';
                }
            }

            // Auto Scroll Function (Updated)
            function startAutoSlider(sliderId) {
                const slider = document.getElementById(sliderId);
                if(!slider) return;

                const intervalId = setInterval(() => {
                    const cardWidth = 115; // 🆕 মিনি-কার্ড (104px + gap) — ছোট বক্স, স্ক্রল-স্টেপ ছোট
                    const maxScroll = slider.scrollWidth - slider.clientWidth;
                    
                    if (slider.scrollLeft >= maxScroll) {
                        slider.scrollTo({ left: 0, behavior: 'smooth' });
                    } else {
                        slider.scrollBy({ left: cardWidth, behavior: 'smooth' });
                    }
                }, 3000); 
            }

            function openTrendingDetail(index) {
                // 🎯 সরাসরি মুভি অবজেক্ট পাঠানো হয় — currentViewMovies ওভাররাইট হলেও ভুল মুভি খুলবে না
                openDetail(index, '', trendingMovies[index]);
            }

            // ✅ Pagination Functions
            function activeCatIsAdult() { return activeCat && String(activeCat).toLowerCase().indexOf('adult') !== -1; }
            async function loadHomeMovies(page = 1) {
                homeCurrentPage = page;
                const list = document.getElementById('movieListHome');
                list.innerHTML = '<div class="skeleton"></div>';
                try {
                    const res = await fetch('/api/list?cat='+activeCat+'&uid='+uid+'&page='+page);
                    const data = await res.json();
                    currentViewMovies = data.movies || [];
                    // 💰 ক্যাটাগরি-ভিত্তিক অ্যাড: নরমাল ক্যাটাগরিতে নরমাল ব্যানার+স্কয়ার অ্যাড,
                    // অ্যাডাল্ট ক্যাটাগরিতে অ্যাডাল্ট টপ ব্যানার + অ্যাডাল্ট স্কয়ার + অ্যাডাল্ট স্পন্সর লিংক
                    // (অ্যাডাল্ট অ্যাড কখনো নরমাল ক্যাটাগরিতে দেখাবে না!)
                    let adultCat = activeCatIsAdult();
                    let hbN = document.getElementById('homeBannerNormal'); let hbA = document.getElementById('homeBannerAdult');
                    if (hbN && hbA) { hbN.style.display = adultCat ? 'none' : 'block'; hbA.style.display = adultCat ? 'block' : 'none'; }
                    // 🧠 CPM: যে টপ-ব্যানার সত্যিই দেখা যাবে শুধু সেটাই মাউন্ট (ক্যাটাগরি বদলালে ক্যাশড iframe রিইউজ —
                    // বারবার নতুন ইম্প্রেশন না)। লুকানো অ্যাডাল্ট ব্যানার পেজ-লোডেই লোড করলে মৃত ইম্প্রেশন জমত।
                    if (adultCat) mountSquareSlot('homeBannerAdult', AD_320_ADULT_CONF);
                    else mountSquareSlot('homeBannerNormal', AD_320_CONF);
                    // ফিড ইন্টারলিভ: প্রতি ৫টা মুভি কার্ডের পর 300x250 স্কয়ার ব্যানার, প্রতি ১০টার পর স্পন্সর অ্যাড কার্ড
                    let html = '';
                    currentViewMovies.forEach(function(m, index) {
                        html += createMovieCard(m, index, 'home');  // 🎬 'home' = নতুন লিস্ট — সিরিজ খুললে সর্বশেষ এপিসোড আগে (শর্টকাট)
                        // 🧠 CPM: প্রতি ৮টা কার্ডে ১টা ব্যানার (আগে ৫-তে ছিল) — কম ঘন ঘন ব্যানার মানে
                        // কম জাঙ্ক ইম্প্রেশন + ইউজার কম বিরক্ত, প্রতি ইম্প্রেশনের ভ্যালু বাড়ে → CPM ওঠে
                        if ((index + 1) % 8 === 0 && index < currentViewMovies.length - 1) html += '<div class="feed-ad-wrap"></div>';
                        if ((index + 1) % 10 === 0 && index < currentViewMovies.length - 1) html += sponsorCardHTML(adultCat);
                    });
                    list.innerHTML = html || '<p style="text-align:center; color:#64748b; padding:30px;">কোনো মুভি পাওয়া যায়নি!</p>';
                    mountFeedAds(list, adultCat ? AD_ADULT_CONF : AD_300_CONF);
                    renderPagination(data.total_pages, homeCurrentPage, 'paginationHome', 'loadHomeMovies');
                } catch(e) {}
            }

            // 💰 ফিড ব্যানার মাউন্ট: প্রতিটা .feed-ad-wrap এ Adsterra iframe (srcdoc) বসানো —
            // প্রতি iframe-এর নিজস্ব window থাকায় atOptions একে অপরকে overwrite করে না
            // 🧠 ইম্প্রেশন হাইজিন: একই জোনের iframe প্রতিবার নতুন করে বানালে ডুপ্লিকেট ইম্প্রেশন জমে —
            // বিজ্ঞাপনদাতার কাছে কোয়ালিটি খারাপ দেখায়, CPM প্রতিদিন পড়ে যায়। তাই reuseKey (স্লট-আইডি)
            // দিলে আগে বানানো iframe-টাই move করে বসানো হয় (move করলে reload হয় না → নতুন ইম্প্রেশন না)।
            // ক্যাশ-কী = জোন + স্লট — একই জোন দুই স্লটে থাকলে এক স্লটের iframe অন্য স্লটে চলে যায় না।
            const adIframeCache = {};
            function makeAdIframe(conf, reuseKey) {
                if (!conf) return null;
                // 🎛️ অ্যাডমিন প্যানেলের ব্যানার-টগল OFF থাকলে কোনো ব্যানার-আইফ্রেমই বানানো হবে না
                // (টগল সার্ভার থেকেই আসে — ব্যানার পুরোপুরি প্যানেল-কন্ট্রোলড)
                if (AD_BANNERS_ON === false) return null;
                let cacheKey = reuseKey ? conf.key + '::' + reuseKey : null;
                if (cacheKey && adIframeCache[cacheKey]) return adIframeCache[cacheKey];
                const f = document.createElement('iframe');
                f.setAttribute('scrolling', 'no');
                f.setAttribute('frameborder', '0');
                f.style.cssText = 'border:0;overflow:hidden;width:' + conf.w + 'px;height:' + conf.h + 'px;max-width:100%;';
                let inner = "<script>atOptions = { 'key' : '" + conf.key + "', 'format' : 'iframe', 'height' : " + conf.h + ", 'width' : " + conf.w + ", 'params' : {} };<\\/script>";
                inner += "<script src='" + conf.src + "'><\\/script>";
                f.srcdoc = "<html><body style='margin:0;padding:0;background:transparent'>" + inner + "</body></html>";
                if (cacheKey) adIframeCache[cacheKey] = f;
                return f;
            }
            // 🧠 স্কয়ার/ব্যানার স্লট — এক সেশনে একই স্লট = এক ইম্প্রেশন,
            // একই iframe আগে থেকেই বসা থাকলে ধুয়ে নতুন বসানো হয় না (CPM প্রোটেকশন)
            function mountSquareSlot(slotId, conf) {
                let slot = document.getElementById(slotId); if (!slot) return;
                let f = makeAdIframe(conf, slotId);
                if (!f) { slot.innerHTML = ''; return; }
                if (slot.firstChild !== f) { slot.innerHTML = ''; slot.appendChild(f); }
            }
            // 🧠 CPM: ফিড-ব্যানার স্ক্রিনে চোখে আসার আগে লোডই হয় না (IntersectionObserver, rootMargin 150px —
            // স্ক্রলে প্রায় চোখে আসতেই লোড হয়ে যায়)। আগে অদেখা, স্ক্রলে-পিছলে-যাওয়া ব্যানারও ইম্প্রেশন খেত —
            // ওই সব ভিউঅ্যাবল-না-হওয়া ইম্প্রেশনের কারণেই বিজ্ঞাপনদাতার বিড পড়ে CPM নামত। এখন প্রতিটা
            // ইম্প্রেশন সত্যিই দেখা ব্যানারের → ভিউঅ্যাবিলিটি স্কোর ভালো → CPM ওঠে।
            const adFeedObserver = ('IntersectionObserver' in window) ? new IntersectionObserver(function(entries) {
                entries.forEach(function(en) {
                    let box = en.target;
                    if (!box.isConnected) { adFeedObserver.unobserve(box); return; }
                    if (!en.isIntersecting) return;
                    adFeedObserver.unobserve(box);
                    if (box.getAttribute('data-mounted')) return;
                    box.setAttribute('data-mounted', '1');
                    let f = makeAdIframe(box.__adConf);
                    if (f) box.appendChild(f);
                });
            }, { rootMargin: '150px 0px' }) : null;
            function mountFeedAds(rootEl, conf) {
                if (!rootEl || !rootEl.querySelectorAll) return;
                rootEl.querySelectorAll('.feed-ad-wrap:not([data-mounted])').forEach(function(box) {
                    box.__adConf = conf || AD_300_CONF;
                    if (adFeedObserver) { adFeedObserver.observe(box); }
                    else { box.setAttribute('data-mounted', '1'); let f = makeAdIframe(box.__adConf); if (f) box.appendChild(f); }
                });
            }

            async function searchMovies(page = 1) { 
                const q = document.getElementById('searchInputMain').value.trim(); 
                const list = document.getElementById('movieListSearch'); 
                if(!q) { list.innerHTML = ''; document.getElementById('paginationSearch').innerHTML = ''; return; } 
                searchCurrentPage = page;
                try { 
                    const res = await fetch('/api/list?q='+encodeURIComponent(q)+'&uid='+uid+'&page='+page); 
                    const data = await res.json(); 
                    currentViewMovies = data.movies || []; 
                    list.innerHTML = currentViewMovies.length > 0 ? currentViewMovies.map(function(m, index) { return createMovieCard(m, index, 'search'); }).join('') : '<p style="text-align:center; color:#64748b;">খুঁজে পাওয়া যায়নি!</p>'; 
                    renderPagination(data.total_pages, searchCurrentPage, 'paginationSearch', 'searchMovies'); 
                } catch(e) {} 
            }

            function renderPagination(totalPages, currentPage, containerId, functionName) {
                const container = document.getElementById(containerId);
                if(totalPages <= 1) { container.innerHTML = ''; return; }
                let html = '';
                html += `<button class="page-btn" onclick="${functionName}(${currentPage - 1})" ${currentPage === 1 ? 'disabled' : ''}><i class="fa-solid fa-chevron-left"></i> Prev</button>`;
                let startPage = Math.max(1, currentPage - 1);
                let endPage = Math.min(totalPages, currentPage + 1);
                if(startPage > 1) { html += `<button class="page-btn" onclick="${functionName}(1)">1</button>`; if(startPage > 2) html += `<span style="color:#64748b;">...</span>`; }
                for(let i = startPage; i <= endPage; i++) { html += `<button class="page-btn ${i === currentPage ? 'active' : ''}" onclick="${functionName}(${i})">${i}</button>`; }
                if(endPage < totalPages) { if(endPage < totalPages - 1) html += `<span style="color:#64748b;">...</span>`; html += `<button class="page-btn" onclick="${functionName}(${totalPages})">${totalPages}</button>`; }
                html += `<button class="page-btn" onclick="${functionName}(${currentPage + 1})" ${currentPage === totalPages ? 'disabled' : ''}>Next <i class="fa-solid fa-chevron-right"></i></button>`;
                container.innerHTML = html;
                window.scrollTo({top:0, behavior:'smooth'});
            }

            function createMovieCard(m, index, srcName) {
                let isFav = userFavs.includes(m._id);
                let isAdult = (m.categories && m.categories.indexOf("Adult Content") !== -1) || (m.title && m.title.toUpperCase().indexOf('18+') !== -1);
                let isVerified = localStorage.getItem('isAdult') === 'true';
                // 🔞 অ্যাডাল্ট কার্ড (১৮+ ভেরিফাই না-করা ইউজারের কাছে): আসল পোস্টারই দেখানো হয় কিন্তু CSS দিয়ে
                // ব্লার করা + ওপরে লাল "18+ 🔒" ব্যাজ — ক্লিক করলেই বয়স-মোডাল (হ্যাঁ চাপলে সব খুলে যাবে)।
                // ভেরিফাই করা ইউজার (isAdult='true') সবকিছু একদম স্বাভাবিক দেখে।
                let adultHidden = isAdult && !isVerified;
                let imgSrc = `/api/image/${m.photo_id}`;
                let imgCls = adultHidden ? ' class="adult-blur-img"' : '';
                let lockOverlay = adultHidden ? `<div class="adult-lock-overlay"><div class="adult-18-badge">18+ 🔒</div></div>` : '';
                let clickAction = adultHidden ? `onclick="verify18(null)"` : `onclick="openDetail(${index}${srcName ? ", '" + srcName + "'" : ''})"`;

                // 🧹 কার্ড ক্লিন-আপ (মালিকের নির্দেশ): 👁 ভিউ ব্যাজ, "N ফাইল" ব্যাজ, 👑 ক্রাউন-ব্যাজ আর মুভির সাল —
                // সব সরানো হয়েছে। কার্ডে এখন শুধু: ভাষা ব্যাজ + কোয়ালিটি পিল + হার্ট; নিচে "টাইম • আপলোড-তারিখ"।
                let filesArr = m.files || [];

                // 🏷️ পোস্টারের উপরে ক্যাটাগরি-ব্যাজ (মালিকের নির্দেশ): ফ্রেন্ড-স্টাইল ফিল্ড গ্রেডিয়েন্ট-পিল,
                // সাদা লেখা — এক সারিতে পাশাপাশি; "Adult Content" দেখানো হয় ছোট লাল "18+" পিল হিসেবে
                // 🆕 "Hollywood" ক্যাটাগরির নাম এখন সব জায়গায় "English" (পুরনো ডাটাও English দেখাবে)
                let catList = (m.categories || []).map(function(c) { return c === 'Adult Content' ? '18+' : catDisp(c); });
                /* 🛠 মালিকের রিকোয়েস্ট: "+N" পিল বাদ — যতগুলো ক্যাটাগরি আছে সবগুলোই ট্যাগ হিসেবে দেখাবে */
                let catPills = catList.map(function(c) { return '<span class="poster-cat' + (c === '18+' ? ' adult' : '') + '">' + c + '</span>'; }).join('');
                let pills = qualityPillsFrom(filesArr.map(function(f) { return f.quality; }), m.quality);
                // ⏱ মেটা-লাইন: আগে "👁 ভিউ", এরপর "X মিনিট আগে", শেষে "৬ ডিসেম্বর, ২০২৬"
                // (ভিউ = পোস্টার/পোস্ট খুললেই কাউন্ট হয় — openDetail-এ countView আগে থেকেই আছে)
                let metaBits = [];
                metaBits.push('👁 ' + (m.views || 0));
                let agoTxt = timeAgo(m.created_at);
                if (agoTxt) metaBits.push(agoTxt);
                let dateTxt = bnFullDate(m.created_at);
                if (dateTxt) metaBits.push(dateTxt);

    return `<div class="movie-card" ${clickAction}>
                <div style="position: relative; flex-shrink: 0;">
                    <img src="${imgSrc}"${imgCls} style="width: 100%; aspect-ratio: 16/9; object-fit: cover;" loading="lazy">
                    ${lockOverlay}
                    <div class="poster-cats">${isNewUpload(m) ? '<span class="mini-new">NEW</span>' : ''}${catPills}</div>
                    ${pills ? `<div class="quality-pills"><i class="fa-solid fa-film"></i> ${pills}</div>` : ''}
                </div>
                <div class="movie-info">
                    <div class="movie-title">${m.title}</div>
                    <div class="movie-meta-row">
                        <div class="left-meta">
                            ${metaBits.length ? `<span class="time-ago">${metaBits.join(' • ')}</span>` : ''}
                        </div>
                    </div>
                </div>
                <button class="fav-btn ${isFav ? 'active' : ''}" onclick="event.stopPropagation(); toggleFav('${m._id}', this)"><i class="fa-solid fa-heart"></i></button>
            </div>`;
            }

            /* ═══ 🎬 সিরিজ পেজিনেশন + ⇅ ক্রম-টগল (নতুন ফিচার — ডাউনলোড পপ-আপের ভিতরে) ═══
               প্রতি পেজে কতগুলো এপিসোড = অ্যাডমিনের সেট করা series_per_page (প্যানেল / /setseriespage)।
               order 'new' = সর্বশেষ এপিসোড আগে (হোম ফিড/নতুন লিস্ট থেকে খুললে — শর্টকাট),
               'old' = EP 1 থেকে (সার্চ/ট্রেন্ডিং/ফেভারিট/ডিপ-লিংক থেকে খুললে)। ⇅ বাটনে যেকোনো ইউজার যেকোনো সময় সুইচ করতে পারে। */
            let seriesState = { files: [], page: 1, perPage: 10, isAdult: false, label: '', order: 'old', tag: '', key: '', src: '' };
            let activeDetailSrc = '';

            // এপিসোড নামের ধরন ধরা: সব কোয়ালিটি "EP ..." হলে চিপে "EP 1-10" লেখা হবে, "Part ..." হলে "Part 1-10", নাহলে শুধু "1-10"
            function detectSeriesLabel(files) {
                try {
                    /* 🚠 ফিক্স: Python স্ট্রিংে \b ব্যাক্স্পেস ব্যাক্সপেইন হয়ে রেজেক্স ভাঙা পড়ত — এখন indexOf দিয়ে নিরাপদ */
                    if (files.length && files.every(function(f) { const q = (f.quality || '').trim().toLowerCase(); return q === 'ep' || q.indexOf('ep ') === 0 || q.indexOf('ep:') === 0; })) return 'EP';
                    if (files.length && files.every(function(f) { const q = (f.quality || '').trim().toLowerCase(); return q === 'part' || q.indexOf('part ') === 0 || q.indexOf('part:') === 0; })) return 'Part';
                } catch(e) {}
                return '';
            }

            // ⇅ ক্রম উল্টানো (রেফারেন্সের "Newest first / Oldest first" টগলের মতো — কিন্তু নিজেদের ব্লু-থিম ডিজাইনে)
            function toggleSeriesOrder() {
                seriesState.order = (seriesState.order === 'new') ? 'old' : 'new';
                renderSeriesPage(1);
            }

            /* 🎞 কম্বাইন্ড/কম্বো ফাইল চেনা (মালিকের নির্দেশ — ওগুলো সবসময় লিস্টের এক প্রান্তে থাকবে):
               'EP 121-128 Combo', 'EP 129-134 Combined', 'Season 1 Combined', 'সিজন 1 কম্বাইন্ড',
               'EP 01-05' (রেঞ্জ-পার্ট) — combo/combined/কম্বাইন্ড/সম্পূর্ণ/season শব্দ থাকা, অথবা
               একই লেবেলে দুই-সংখ্যার ঊর্ধ্বমুখী রেঞ্জ (EP 129-134) থাকলেই কম্বাইন্ড। '1080p', 'EP 5' — না। */
            function isComboToken(q) {
                const s = String(q || '');
                if (/combo|combined|কম্বাইন্ড|সম্পূর্ণ|সম্পুর্ণ|season|সিজন/i.test(s)) return true;
                const nums = s.match(/\\d+/g) || [];
                return nums.length >= 2 && parseInt(nums[1], 10) > parseInt(nums[0], 10);
            }

            function renderSeriesPage(page) {
                const st = seriesState, perPage = Math.max(1, st.perPage || 10);
                // 🎞 কম্বাইন্ড/কম্বো ফাইল আলাদা করা — EP-পেজিনেশন শুধু আলাদা এপিসোডগুলোর উপর চলে;
                // কম্বাইন্ডগুলো সবসময় লিস্টের এক প্রান্তে (ডিফল্ট সবার নিচে, অ্যাডমিন চাইলে সবার উপরে) —
                // ⇅ ক্রম উল্টালেও এদের অবস্থান বদলায় না ("কম্বাইন্ড সবসময় নিচে ফ্লোতে থাকবে" — মালিকের নির্দেশ)
                const comboPos = (adSettings.combo_position === 'top') ? 'top' : 'bottom';
                const normalFiles = st.files.filter(function(f) { return !isComboToken(f.quality); });
                const comboFiles = st.files.filter(function(f) { return isComboToken(f.quality); });
                const total = normalFiles.length;
                const totalPages = Math.max(1, Math.ceil(total / perPage));
                if (page < 1) page = 1;
                if (page > totalPages) page = totalPages;
                st.page = page;
                const desc = (st.order === 'new');
                // 🎯 এই পেজের এপিসোডগুলো: 'old' = EP 1 থেকে ধাপে ধাপে, 'new' = সর্বশেষ (যেমন EP 40) আগে, তারপর 39, 38...
                let pageFiles, lo, hi;
                if (desc) {
                    hi = total - (page - 1) * perPage; lo = Math.max(1, hi - perPage + 1);
                    pageFiles = normalFiles.slice(Math.max(0, total - page * perPage), total - (page - 1) * perPage).slice().reverse();
                } else {
                    lo = (page - 1) * perPage + 1; hi = Math.min(page * perPage, total);
                    pageFiles = normalFiles.slice(lo - 1, hi);
                }
                // 🏷️ NEW/END ব্যাজ সর্বশেষ (আলাদা) এপিসোডের বাটনে বসবে — ক্রম উল্টালেও ব্যাজ এপিসোড ফলো করে (রেফারেন্সের মতো)
                const newEpId = total ? normalFiles[total - 1].id : null;
                // ⇅ ক্রম-টগলের লেখা/আইকন — বর্তমান ক্রমই বাটনে দেখায় (রেফারেন্স: "Oldest first / Newest first")
                const orderTxt = desc ? 'Newest first' : 'Oldest first';
                const orderIcon = desc ? 'arrow-down-short-wide' : 'arrow-up-short-wide';
                let btnsHtml = pageFiles.map(function(f, i) {
                    let isFree = f.is_unlocked || isUserVip || unlockState.unlocked || clientUnlockedFiles.has(String(f.id));
                    let fq = (f.quality && f.quality !== 'Main') ? f.quality : 'HD';
                    let tagBadge = (st.tag && f.id === newEpId) ? `<span class="ep-tag-badge ${st.tag === 'NEW' ? 'tag-new' : 'tag-end'}">${st.tag}</span>` : '';
                    return `<button class="dl-file-btn ${isFree ? 'unlocked' : ''}" style="animation-delay:${(i * 0.05).toFixed(2)}s" onclick="handleFileClick('${f.id}', ${isFree ? 'true' : 'false'}, ${st.isAdult ? 'true' : 'false'})"><span><i class="fa-solid fa-${isFree ? 'lock-open' : 'lock'}"></i> Download ${fq}</span>${tagBadge}<i class="fa-solid fa-chevron-right dl-chev"></i></button>`;
                }).join('');
                // ১টার বেশি পেজ হলে উপরে পেজ-চিপস + ‹ › তীর + ⇅ ক্রম-টগল বসবে; ১ পেজ হলে বাটনগুলোই শুধু (আগের মতো)
                if (totalPages > 1) {
                    let chips = '';
                    for (let p = 1; p <= totalPages; p++) {
                        let s, e, range;
                        if (desc) { e = total - (p - 1) * perPage; s = Math.max(1, e - perPage + 1); range = e + '-' + s; }  // নতুন আগে: "EP 47-38" — যেটা আগে দেখায় সেটা আগে
                        else { s = (p - 1) * perPage + 1; e = Math.min(p * perPage, total); range = s + '-' + e; }
                        chips += `<button class="ep-page-chip ${p === page ? 'active' : ''}" onclick="renderSeriesPage(${p})">${st.label ? st.label + ' ' : ''}${range}</button>`;
                    }
                    const orderIcon2 = desc ? 'arrow-down-short-wide' : 'arrow-up-short-wide';
                    btnsHtml = `<div class="ep-pagination">
                            <button class="ep-nav-btn" ${page <= 1 ? 'disabled' : ''} onclick="renderSeriesPage(${page - 1})" aria-label="Previous page"><i class="fa-solid fa-chevron-left"></i></button>
                            <div class="ep-chip-row">${chips}</div>
                            <button class="ep-nav-btn" ${page >= totalPages ? 'disabled' : ''} onclick="renderSeriesPage(${page + 1})" aria-label="Next page"><i class="fa-solid fa-chevron-right"></i></button>
                            <button class="ep-order-btn" onclick="toggleSeriesOrder()" title="Toggle episode order"><i class="fa-solid ${orderIcon2}"></i> ${orderTxt}</button>
                        </div>
                        <div class="ep-page-indicator"><i class="fa-regular fa-file-lines"></i> Page ${page}/${totalPages}${st.label ? ` &nbsp;•&nbsp; <i class="fa-solid fa-clapperboard"></i> ${total} ${st.label === 'Part' ? 'Parts' : 'Episodes'}` : ''}</div>` + btnsHtml;
                } else if (total > 1) {
                    // 🧭 এক-পেজের লিস্টেও ক্রম-টগল কর্নারে থাকবে (রেফারেন্সের মতো — ৫টা EP এক পেজে হলেও
                    // ইউজার Oldest first ↔ Newest first উল্টাতে পারবে)
                    btnsHtml = `<div class="ep-pagination" style="justify-content:flex-end;">
                            ${st.label ? `<span class="ep-page-indicator" style="background:none; border:none; padding:0;"><i class="fa-solid fa-clapperboard"></i> ${total} ${st.label === 'Part' ? 'Parts' : 'Episodes'}</span>` : ''}
                            <button class="ep-order-btn" onclick="toggleSeriesOrder()" title="Toggle episode order"><i class="fa-solid ${orderIcon}"></i> ${orderTxt}</button>
                        </div>` + btnsHtml;
                }
                // 🎞 কম্বাইন্ড/কম্বো বাটনগুলো — ডিফল্টে সবার নিচে (অ্যাডমিন 'উপরে' সেট করলে সবার উপরে);
                // পেজিনেশনের বাইরে — যে পেজে থাকুক ইউজার কম্বাইন্ড ফাইলটা সাথে সাথে দেখতে পাবে
                if (comboFiles.length) {
                    const comboHtml = comboFiles.map(function(f) {
                        let isFree = f.is_unlocked || isUserVip || unlockState.unlocked || clientUnlockedFiles.has(String(f.id));
                        let fq = (f.quality && f.quality !== 'Main') ? f.quality : 'HD';
                        return `<button class="dl-file-btn ${isFree ? 'unlocked' : ''}" onclick="handleFileClick('${f.id}', ${isFree ? 'true' : 'false'}, ${st.isAdult ? 'true' : 'false'})"><span><i class="fa-solid fa-${isFree ? 'lock-open' : 'lock'}"></i> Download ${fq}</span><i class="fa-solid fa-chevron-right dl-chev"></i></button>`;
                    }).join('');
                    btnsHtml = (comboPos === 'top') ? (comboHtml + btnsHtml) : (btnsHtml + comboHtml);
                }
                document.getElementById('fileButtonsContainer').innerHTML = btnsHtml;
                // অ্যাক্টিভ চিপটা চিপ-রো-তে মাঝখানে এনে দেখানো (বড় সিরিজে সুবিধা)
                const chipRow = document.querySelector('.ep-chip-row');
                const activeChip = document.querySelector('.ep-page-chip.active');
                if (chipRow && activeChip) { chipRow.scrollLeft = activeChip.offsetLeft - (chipRow.clientWidth - activeChip.offsetWidth) / 2; }
            }

            // ✅ openDetail — এখন মোডালের বদলে ফুল "Video Details" পেজ (রেফারেন্স লেআউট):
            // ফুল পোস্টার + লাইক/ডাউনলোড/ভোট/শেয়ার স্ট্যাট + Save Later + রেটিং পোল
            function openDetail(index, srcName, movieObj) {
                let arr = srcName === 'fav' ? favMovies : (srcName === 'saved' ? savedMovies : currentViewMovies);
                let m = movieObj || arr[index];
                if(!m) return;
                // 🔙 ব্যাক করলে যেন আগের ট্যাব + হুবহু আগের স্ক্রল পজিশনে ফেরা যায়
                let activeSec = document.querySelector('.page-section.active');
                if (activeSec && activeSec.id !== 'tabDetails') {
                    detailsReturnTab = activeSec.id.replace(/^tab/, '');
                    detailsReturnTab = detailsReturnTab.charAt(0).toLowerCase() + detailsReturnTab.slice(1);
                    detailsReturnScroll = window.scrollY || 0;
                }
                activeDetailMovie = m;
                activeDetailSrc = srcName || '';  // 🎬 সিরিজ ক্রমের ডিফল্ট ঠিক করে (হোম = নতুন আগে, বাকি সব = পুরাতন আগে)
                countView(m);  // 👁 পোস্ট খুললেই ভিউ কাউন্ট (ডাউনলোড থেকে আলাদা — রিপোর্ট ফিক্স #১)
                // সব ট্যাব লুকিয়ে ডিটেইলস পেজ দেখানো
                document.querySelectorAll('.page-section').forEach(function(el) { el.classList.remove('active'); });
                document.querySelectorAll('.nav-item').forEach(function(el) { el.classList.remove('active'); });
                document.getElementById('tabDetails').classList.add('active');
                updateTopAdBar();
                window.scrollTo({top:0, behavior:'auto'});
                renderDetailsPage(m);
                loadDetailsStats(m);
            }

            function detailMovieId(m) { return (m.files && m.files.length && m.files[0] && m.files[0].id) ? m.files[0].id : m._id; }
            function detailTitle(m) { return m.title || 'Unknown Movie'; }
            // 👁 ভিউ কাউন্ট রিকোয়েস্ট — সার্ভার নিজেই ২৪ ঘণ্টার ডুপ্লিকেট আটকায় (১ ইউজার × ১ পোস্ট × ১ দিন = ১ ভিউ)।
            // ফায়ার-অ্যান্ড-ফরগেট: ব্যর্থ হলেও UI আটকাবে না। সফল হলে ডিটেইলস-পেজের ভিউ নাম্বারটা লাইভ আপডেট হয়।
            async function countView(m) { try { let mid = detailMovieId(m); if (!mid || mid === 'undefined' || mid === 'null') return; const res = await fetch('/api/web/view', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({movie_id: mid, initData: INIT_DATA})}); const d = await res.json(); if (d && d.ok && typeof d.views === 'number') { let el = document.getElementById('detailViewsNum'); if (el) el.innerText = d.views; } } catch(e) {} }
            function closeDetails() {
                // 🔙 আগের ট্যাবে (হোম/সার্চ/ফেভ...) ফেরা + স্ক্রল হুবহু আগের জায়গায় — ফিড আর রিলোড হয় না
                let navMap = {home:0, search:1, history:2, fav:3, favorites:3, saved:3, profile:4};  // Surprise ট্যাব সরানো হয়েছে — নতুন নেভ: Home, Search, History, Saved, Profile
                let navs = document.querySelectorAll('.nav-item');
                let idx = (navMap[detailsReturnTab] !== undefined) ? navMap[detailsReturnTab] : 0;
                switchTab(detailsReturnTab || 'home', navs[idx] || null, {noReload: true, noScrollTop: true});
                setTimeout(function(){ window.scrollTo({top: detailsReturnScroll || 0, behavior: 'auto'}); }, 60);
            }
            // 🧠 CPM: ডাউনলোড-পপআপ মোডাল ১০ম রাউন্ডে সরানো হয়েছে — কোয়ালিটি-বাটন এখন মুভি-পেজেই
            // (আনলক-জোনের নিচে); openDownloadModal-ও বাদ — কোনো জায়গা থেকে ডাকা হয় না
            // 💰 পোস্টার রিট্রাই (capture-phase: img error বাবল করে না): টেলিগ্রাম লিংক মরলে
            // একবার ?r=1 দিয়ে সার্ভার থেকে ফ্রেশ লিংক নেয়; তাতেও না এলে ৩০-দিন-ক্যাশ করা প্লেসহোল্ডার
            document.addEventListener('error', function(e) {
                try {
                    var el = e.target;
                    if (!el || el.tagName !== 'IMG' || !el.src || el.src.indexOf('/api/image/') === -1) return;
                    if (!el.dataset.mbxRetry) {
                        el.dataset.mbxRetry = '1';
                        var mm = el.src.match(/api\\/image\\/([^?\\/]+)/);
                        if (mm) { el.src = '/api/image/' + mm[1] + '?r=1'; return; }
                    }
                    if (el.dataset.mbxRetry === '1') { el.dataset.mbxRetry = '2'; el.src = '/api/poster.svg'; }
                } catch (err) {}
            }, true);

            function fmtCount(n) { n = n || 0; if (n >= 1000000) return (n/1000000).toFixed(1) + 'M'; if (n >= 1000) return (n/1000).toFixed(1) + 'K'; return String(n); }
            // 🆕 বাংলা সংখ্যা (১ ২ ৩...) — আজকের আপলোড কাউন্ট-ব্যাজে ব্যবহার হয় (মালিকের নির্দেশ)
            function bnDigit(n) { const mp = {'0':'০','1':'১','2':'২','3':'৩','4':'৪','5':'৫','6':'৬','7':'৭','8':'৮','9':'৯'}; return String(n).replace(/[0-9]/g, function(d) { return mp[d] || d; }); }
            /* 🆕 ক্যাটাগরি-নাম ম্যাপিং (মালিকের নির্দেশ): "Hollywood" ক্যাটাগরির নাম এখন সব জায়গায় "English" —
               পুরনো মুভিগুলোতে DB-তে Hollywood ট্যাগ থাকলেও ডিসপ্লেতে English দেখাবে (ফিল্টারে দুটোই মেলে) */
            function catDisp(c) { return c === 'Hollywood' ? 'English' : c; }

            function renderDetailsPage(m) {
                document.getElementById('detailImg').src = `/api/image/${m.photo_id}`;
                document.getElementById('detailTitle').innerText = detailTitle(m);
                // 🎞 কোয়ালিটি লিস্ট ("পার্ট" লেখা নেই — মানুষ যেন ভুল বুঝে মুভির আলাদা পার্ট মনে না করে)
                let filesArr = m.files || [];
                let quals = filesArr.map(function(f) { return (f.quality && f.quality !== 'Main') ? f.quality : 'HD'; });
                quals = quals.filter(function(v, i) { return quals.indexOf(v) === i; });
                if (!quals.length) quals = [(m.quality && m.quality !== 'Main') ? m.quality : 'HD'];
                /* 🆕 সিরিজের ডিটেইল-মেটায় সব এপিসোডের লম্বা লিস্টের বদলে রেঞ্জ: "EP 135-140"
                   (মালিকের নির্দেশ — পোস্টারে কোয়ালিটি যেমন থাকে, সিরিজে EP-রেঞ্জ থাকবে);
                   মুভিতে আগের মতোই কোয়ালিটি-লিস্ট। EP-রেঞ্জের সাথে 480p-জাতীয় টোকেনও থাকলে সেটাও দেখায় */
                // 👁 ভিউ + 🎞 কোয়ালিটি-কাউন্ট লাইন (মালিকের ১০ম রাউন্ড: "কতজন দেখলো + কয়টা কোয়ালিটি আছে")
                let epMeta = epRangeLabel(quals);
                let qualsShow = epMeta ? quals.filter(function(q) { return !/^(?:EP|AP|Episode)\\s*[._\\-#]?\\s*\\d/i.test(String(q)); }) : quals;
                let qualsText = epMeta ? [epMeta].concat(qualsShow).join(' • ') : quals.join(' • ');
                document.getElementById('detailViewsLine').innerHTML = `<span class="dvl-item"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2"><path d="M1 12s4-8 11-8 11 8 11 8-4 8-11 8-11-8-11-8z"/><circle cx="12" cy="12" r="3"/></svg> <b id="detailViewsNum">${m.views || 0}</b> বার দেখা হয়েছে</span> <span class="dvl-dot">•</span> <span class="dvl-item"><svg viewBox="0 0 24 24" width="15" height="15" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><rect x="2" y="4" width="20" height="16" rx="2"/><path d="M7 4v16M17 4v16M2 9h5M2 15h5M17 9h5M17 15h5"/></svg> ${bnDigit(quals.length || 1)} টি কোয়ালিটি${qualsText ? ' <span class="dvl-sub">(' + qualsText + ')</span>' : ''}</span>`;
                // 📁 ক্যাটাগরি-ফোল্ডার চিপ (মালিক: "ফোল্ডারের ভিতর জিনিসটা সুন্দর লাগে") — মুভি#-চিপ নেই (দরকার নেই)
                let _cats = (m.categories || []).filter(function(c) { return c && c !== 'Adult Content'; });
                document.getElementById('detailFolderChip').innerHTML = _cats.length ? _cats.slice(0, 3).map(function(c) { return `<span class="folder-cat-chip"><svg viewBox="0 0 24 24" width="13" height="13" fill="currentColor"><path d="M10 4H4c-1.1 0-2 .9-2 2v12c0 1.1.9 2 2 2h16c1.1 0 2-.9 2-2V8c0-1.1-.9-2-2-2h-8l-2-2z"/></svg> ${catDisp(c)}</span>`; }).join('') : '';
                loadUnlockState(m);  // 🔓 আনলক-অবস্থা (অ্যাড-প্রগ্রেস/৩০-কয়েন/VIP) — সার্ভার থেকে

                let isAdult = (m.categories && m.categories.indexOf("Adult Content") !== -1) || (m.title && m.title.toUpperCase().indexOf('18+') !== -1);
                activeIsAdult = isAdult;

                // ✅ ডাউনলোড সেকশন — আগে পপ-আপ মোডালে ছিল, এখন পেজেই (renderSeriesPage পেজ-কনটেইনারে লেখে);
                // কোয়ালিটি-বাটনের লক এখন আনলক-সিস্টেম ফলো করে (unlocked → সব বাটন খোলা)
                let btnsHtml = "";
                if (filesArr.length > 0) {
                    // 🎬 সিরিজ (নতুন ফিচার): এপিসোড পেজে পেজে (প্রতি পেজে series_per_page টা) + ⇅ ক্রম-টগল +
                    // 🏷️ NEW/END ব্যাজ — সব ডাউনলোড পপ-আপের ভিতরেই (আগে সব বাটন একসাথে চাপা পড়ত)
                    seriesState.files = filesArr;
                    seriesState.perPage = adSettings.series_per_page || 10;
                    seriesState.isAdult = !!isAdult;
                    seriesState.label = detectSeriesLabel(filesArr);
                    seriesState.tag = m.tag || '';
                    // একই মুভি + একই সোর্সে আবার রেন্ডার হলে (স্ট্যাট রিলোড) ইউজারের বেছে নেওয়া ক্রম থাকে;
                    // নতুন মুভি বা সোর্স বদলালে (হোম ↔ সার্চ ইত্যাদি) সোর্স অনুযায়ী ডিফল্ট ক্রমে ফিরে যায়
                    // 🧭 ডিফল্ট ক্রম এখন অ্যাডমিন প্যানেল থেকে কন্ট্রোল হয় (ডিফল্ট 'old' = ছোট→বড়: EP 1 → 10,
                    //    480p → 1080p); ⚡ চালু থাকলে আগের সিরিজে নতুন EP যোগ হওয়ার ২৪ ঘণ্টা পর্যন্ত অটো 'new'
                    //    (মালিকের নির্দেশ: "৬ নাম্বার এপিসোড শেয়ার করলে উল্টানো হয়ে যাবে — একদিনের জন্য,
                    //    NEW-ট্যাগ এপিসোড ইউজার সাথে সাথে পাবে; পরে নিজে থেকেই ডিফল্টে ফিরে যাবে");
                    //    ⇅ বাটনে ইউজার যেকোনো সময় নিজের পছন্দমতো টগল করতে পারবে
                    if (seriesState.key !== detailTitle(m) || seriesState.src !== activeDetailSrc) {
                        seriesState.key = detailTitle(m); seriesState.src = activeDetailSrc;
                        seriesState.order = (adSettings.auto_flip_on_new !== false && m.auto_new_first) ? 'new' : (adSettings.series_default_order === 'new' ? 'new' : 'old');
                    }
                    renderSeriesPage(1);
                } else {
                    let isFree = isUserVip || unlockState.unlocked || clientUnlockedFiles.has(String(m._id));
                    btnsHtml = `<button class="dl-file-btn ${isFree ? 'unlocked' : ''}" onclick="handleFileClick('${m._id}', ${isFree ? 'true' : 'false'}, ${isAdult ? 'true' : 'false'})"><span><i class="fa-solid fa-${isFree ? 'lock-open' : 'lock'}"></i> Download ${quals[0]}</span><i class="fa-solid fa-chevron-right dl-chev"></i></button>`;
                }

                if (filesArr.length === 0) document.getElementById('fileButtonsContainer').innerHTML = btnsHtml;
                // 🚫 মালিকের ১২শ রাউন্ড: ব্যানার-অ্যাড সম্পূর্ণ বাদ — সব ব্যানার-স্লট খালি/লুকানো,
                // কোনো ব্যানার-ইম্প্রেশন যাবে না (স্পন্সর-কার্ডটা থাকবে — ওটা ব্যানার-নেটওয়ার্ক নয়)
                document.getElementById('dlSponsorSlot').innerHTML = sponsorCardHTML(isAdult);
                document.querySelectorAll('#dlBannerNormal, #dlBannerAdult, #detailBannerNormal, #detailBannerAdult').forEach(function(el) { if (el) { el.style.display = 'none'; el.innerHTML = ''; } });
                { let _sq = document.getElementById('dlSquareSlot'); if (_sq) { _sq.style.display = 'none'; _sq.innerHTML = ''; } }
                setSaveUI(false);
            }

            async function loadDetailsStats(m) {
                try {
                    const res = await fetch('/api/web/details/' + detailMovieId(m) + '?uid=' + uid);
                    const d = await res.json();
                    if (!d || !d.movie) return;
                    // গ্রুপ করা আসল ডেটা দিয়ে আপডেট (ডিপ-লিংক/ট্রেন্ডিং থেকে এলেও পার্ট লিস্ট ঠিক থাকে)
                    /* 🛠 সার্ভারের ফ্রেশ ডাটা (is_unlocked) প্রাধান্য পাবে — আনলক করা কোয়ালিটি পোস্টারে সাথে সাথে 🔓 দেখাবে */
                    activeDetailMovie = Object.assign({}, m, d.movie);
                    /* 🛠 ফিক্স (মালিকের স্ক্রিনশট-১): মুভি খুললেই সার্ভারের ফ্রেশ আনলক-অবস্থা রেন্ডারে বসে —
                       আনলক করা 480p/720p আবার ঢুকলেও এখন 🔓 দেখাবে, আনলক-মোডাল আর আসবে না */
                    try { (d.movie.files || []).forEach(function(f) { if (f.is_unlocked) clientUnlockedFiles.add(String(f.id)); }); } catch(e2) {}
                    renderDetailsPage(activeDetailMovie);
                    // 👁 ডিটেইলস API-র আসল ভিউ কাউন্ট দিয়ে ভিউ-লাইন আপডেট (১০ম রাউন্ডে স্ট্যাট-রো সরানো — শুধু ভিউ+কোয়ালিটি লাইন)
                    if (typeof d.views === 'number') { let vEl = document.getElementById('detailViewsNum'); if (vEl) vEl.innerText = d.views; }
                } catch(e) {}
            }

            /* ❤️ লাইক সিস্টেম — ইউনিক: হার্ট পপ + ছোট হার্টগুলো উপরে উড়ে যাওয়া + কাউন্ট বাম্প */
            function heartBurst(btn) {
                if (!btn) return;
                let r = btn.getBoundingClientRect();
                let colors = ['#ef4444','#f43f5e','#ec4899','#fb7185'];
                for (let i = 0; i < 7; i++) {
                    let h = document.createElement('span');
                    h.className = 'burst-heart';
                    h.innerHTML = '<i class="fa-solid fa-heart"></i>';
                    h.style.left = (r.left + r.width/2 - 8) + 'px';
                    h.style.top = (r.top + r.height/2 - 8) + 'px';
                    h.style.setProperty('--tx', (Math.random()*140-70) + 'px');
                    h.style.setProperty('--ty', (-55 - Math.random()*95) + 'px');
                    h.style.fontSize = (10 + Math.random()*9) + 'px';
                    h.style.color = colors[i % colors.length];
                    document.body.appendChild(h);
                    (function(el){ setTimeout(function(){ el.remove(); }, 900); })(h);
                }
            }
            function bumpStat(id) {
                let el = document.getElementById(id);
                if (!el) return;
                el.classList.remove('bump'); void el.offsetWidth; el.classList.add('bump');
            }
            function setLikeUI(liked, count) {
                let b = document.getElementById('likeBtn');
                b.classList.toggle('liked', !!liked);
                b.innerHTML = `<i class="fa-${liked ? 'solid' : 'regular'} fa-heart"></i> ${liked ? 'Liked' : 'Like'} · ${fmtCount(count)}`;
                let sl = document.getElementById('statLikes');
                if (sl.innerText !== fmtCount(count)) { sl.innerText = fmtCount(count); bumpStat('statLikes'); }
            }
            async function toggleLike() {
                if (!activeDetailMovie) return;
                if (!uid) { tg.showAlert('বট থেকে অ্যাপ খুলে লাইক দিতে পারবেন!'); return; }
                try {
                    const res = await fetch('/api/web/like/toggle', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({movie_id: detailMovieId(activeDetailMovie), initData: INIT_DATA})});
                    const d = await res.json();
                    if (d.ok) {
                        setLikeUI(d.liked, d.likes); detailStats.likes = d.likes;
                        let b = document.getElementById('likeBtn');
                        b.classList.remove('like-pop'); void b.offsetWidth; b.classList.add('like-pop');
                        if (d.liked) heartBurst(b);
                        if (tg.HapticFeedback && tg.HapticFeedback.impactOccurred) { try { tg.HapticFeedback.impactOccurred('light'); } catch(e) {} }
                    }
                } catch(e) {}
            }

            /* 💾 সেভ লেটার */
            function setSaveUI(saved) {
                // 🤍 মালিকের ১০ম রাউন্ড: Save-বাটন এখন পোস্টারের উপরে (ওভারলে) — সেটাই আপডেট হয়
                let b = document.getElementById('povSaveBtn');
                if (!b) return;
                b.classList.toggle('saved', !!saved);
                let t = document.getElementById('povSaveTxt');
                if (t) t.innerText = saved ? 'Saved' : 'Save';
            }
            async function toggleSaved() {
                if (!activeDetailMovie) return;
                if (!uid) { tg.showAlert('বট থেকে অ্যাপ খুলে সেভ করতে পারবেন!'); return; }
                try {
                    const res = await fetch('/api/web/saved/toggle', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({movie_id: detailMovieId(activeDetailMovie), initData: INIT_DATA})});
                    const d = await res.json();
                    if (d.ok) setSaveUI(d.saved);
                } catch(e) {}
            }

            /* 📤 শেয়ার (মালিকের নতুন সিস্টেম): শেয়ার-ডায়ালগে সরাসরি মুভির লিঙ্ক — "আপনার বন্ধুদেরকে এই লিঙ্কটা
               শেয়ার করলে সে-ও আপনার মতন এই মুভিটা দেখতে পারবে।" বন্ধু লিঙ্কে ক্লিক করলেই সেইম মুভিতে চলে আসবে;
               🆕 মালিকের ১১শ রাউন্ড (স্ক্রিনশট-৪): লিঙ্ক এখন ?start=m_<id> — বন্ধু ক্লিক করলে **বটে স্টার্ট নেয়**:
               নতুন বন্ধু হলে বট /start কমান্ড নিয়ে রেজিস্ট্রেশন হবে, পুরনো হলে সরাসরি মুভি-পোস্টার-কার্ড
               (লগ-চ্যানেল ফ্লো) দেখাবে; দুই ক্ষেত্রেই কার্ডের Watch Now → মুভি-পেজ। */
            async function shareMovie() {
                if (!activeDetailMovie) return;
                let mid = detailMovieId(activeDetailMovie);
                let url = 'https://t.me/' + BOT_USERNAME + '?start=m_' + mid;
                let _shTxt = '🎬 ' + detailTitle(activeDetailMovie) + ' — এই লিঙ্কে ক্লিক করলেই আমার মতো আপনিও এই মুভিটা দেখতে পারবেন! 👇';
                try {
                    tg.openTelegramLink('https://t.me/share/url?url=' + encodeURIComponent(url) + '&text=' + encodeURIComponent(_shTxt));
                } catch(e) { window.open('https://t.me/share/url?url=' + encodeURIComponent(url) + '&text=' + encodeURIComponent(_shTxt), '_blank'); }
                try {
                    const res = await fetch('/api/web/share', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({movie_id: mid, initData: INIT_DATA})});
                    await res.json();  // (১০ম রাউন্ডে স্ট্যাট-রো সরানো — শুধু সার্ভার-কাউন্ট বসায়)
                } catch(e) {}
            }

            /* 🗳️ রেটিং পোল (কমেন্ট সিস্টেমের বদলে) — রেফারেন্স ডিজাইন হুবহু:
               এক ইউজার এক ভোট — ভোট বদলানো যায়, উঠানো যায় না; হ্যাপটিক + অ্যানিমেশনসহ */
            function escHtml(s) { return String(s == null ? '' : s).replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;'); }
            const POLL_OPTIONS = [
                {key: 'must', emoji: '🔥', title: 'Must Watch', sub: 'অবশ্যই দেখুন'},
                {key: 'good', emoji: '👍', title: 'Good', sub: 'ভালো লেগেছে'},
                {key: 'avg', emoji: '😐', title: 'Average', sub: 'মোটামুটি'}
            ];
            function pollOptionHtml(o, count, voted, idx) {
                return `<div class="poll-opt ${o.key}${voted ? ' voted' : ''}" style="animation-delay:${(idx * 0.08).toFixed(2)}s" onclick="votePoll('${o.key}')">
                    <div class="poll-check"><i class="fa-solid fa-check"></i></div>
                    <div class="poll-emoji">${o.emoji}</div>
                    <div class="poll-txt"><div class="poll-title">${o.title}</div><div class="poll-sub">${o.sub}</div></div>
                    <div class="poll-count" id="pollCount_${o.key}">${count}</div>
                </div>`;
            }
            function renderPoll(full) {
                let box = document.getElementById('pollOptions');
                if (full || !box.children.length) {
                    // প্রথম রেন্ডার — স্ট্যাগার্ড স্লাইড-ইন অ্যানিমেশনসহ সব কার্ড
                    box.innerHTML = POLL_OPTIONS.map(function(o, i) { return pollOptionHtml(o, pollState.counts[o.key] || 0, pollState.user_vote === o.key, i); }).join('');
                } else {
                    // ভোটের পরে — শুধু কাউন্ট/ভোটেড স্টেট আপডেট (এন্ট্রি অ্যানিমেশন আবার চলবে না)
                    POLL_OPTIONS.forEach(function(o) {
                        let el = box.querySelector('.poll-opt.' + o.key); if (!el) return;
                        el.querySelector('.poll-count').innerText = pollState.counts[o.key] || 0;
                        el.classList.toggle('voted', pollState.user_vote === o.key);
                    });
                }
                document.getElementById('pollBar').style.width = pollState.percent + '%';
                document.getElementById('pollPercent').innerText = pollState.percent + '%';
                document.getElementById('pollTotal').innerText = pollState.total + ' votes';
                let note = document.getElementById('pollNote');
                if (pollState.user_vote) {
                    let my = POLL_OPTIONS.filter(function(o) { return o.key === pollState.user_vote; })[0] || POLL_OPTIONS[0];
                    note.innerHTML = '✅ আপনার ভোট: <b>' + my.emoji + ' ' + my.title + '</b> — ভোট উঠানো যাবে না, অন্য অপশনে চেপে বদলাতে পারবেন।';
                } else {
                    note.textContent = 'আপনার ভোট দিন — একবার ভোট দিলে তা আর উঠানো যাবে না, চাইলে অন্য অপশনে বদলাতে পারবেন।';
                }
            }
            async function loadPoll(m) {
                if (!m) return;
                try {
                    const res = await fetch('/api/web/poll/' + detailMovieId(m) + '?uid=' + (uid || 0));
                    const d = await res.json();
                    pollState = {counts: d.counts || {}, total: d.total || 0, percent: d.percent || 0, user_vote: d.user_vote || null};
                    renderPoll(true);
                } catch(e) {
                    document.getElementById('pollOptions').innerHTML = '<div class="poll-note">পোল লোড করা যায়নি।</div>';
                }
            }
            async function votePoll(option) {
                if (!activeDetailMovie) return;
                if (!uid) { tg.showAlert('বট থেকে অ্যাপ খুলে ভোট দিতে পারবেন!'); return; }
                // 🚫 ভোট উঠানো যাবে না — একই অপশনে আবার চাপলে জানিয়ে দেওয়া হয়; অন্য অপশনে চাপলে ভোট বদলাবে
                if (pollState.user_vote === option) {
                    try { tg.HapticFeedback.impactOccurred('rigid'); } catch(e) {}
                    tg.showAlert('আপনি ইতিমধ্যে এই ভোটটি দিয়েছেন — ভোট উঠানো যায় না। চাইলে অন্য অপশনে চেপে বদলাতে পারবেন!');
                    return;
                }
                try { tg.HapticFeedback.impactOccurred('medium'); } catch(e) {}
                try { if (navigator.vibrate) navigator.vibrate(60); } catch(e) {}
                let emojiEl = document.querySelector('.poll-opt.' + option + ' .poll-emoji');
                if (emojiEl) { emojiEl.classList.remove('bounce'); void emojiEl.offsetWidth; emojiEl.classList.add('bounce'); }
                try {
                    const res = await fetch('/api/web/poll/vote', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({movie_id: detailMovieId(activeDetailMovie), option: option, initData: INIT_DATA})});
                    const d = await res.json();
                    if (d.ok) {
                        pollState = {counts: d.counts || {}, total: d.total || 0, percent: d.percent || 0, user_vote: d.user_vote || null};
                        renderPoll(false);
                        let cnt = document.getElementById('pollCount_' + option);
                        if (cnt) { cnt.classList.add('pop'); setTimeout(function() { cnt.classList.remove('pop'); }, 460); }
                        detailStats.votes = pollState.total;
                        document.getElementById('statVotes').innerText = fmtCount(pollState.total);
                    } else { tg.showAlert('⚠️ ভোট দেওয়া যায়নি! আবার চেষ্টা করুন।'); }
                } catch(e) {}
            }
            
            // 🎯 ফিক্স: আগে অ্যাড গেট (adModal) ডাউনলোড পপ-আপের পেছনে খুলে যেত — DOM-এ আগে আর
            // z-index সমান হওয়ায় পপ-আপটাই উপরে থেকে গেট ঢেকে দিত, ইউজার মনে করত "বাগে চলে গেছে"।
            // এখন: পপ-আপ বন্ধ করে সাথে সাথে শর্ত/অ্যাড পেজ সামনে আসবে; VIP ছাড়া সবাই গেট দেখবে
            // (আনলকড হোক বা না হোক), তারপর বিজ্ঞাপন দেখে ফাইল পাবে। 💎 VIP সরাসরি ফাইল পায়।
            // 🔓 আনলক-স্টেট (মালিকের ১০ম রাউন্ড): এই মুভি/সিরিজে সব কোয়ালিটি আনলক কি না —
            // ৪টা অ্যাড (ডিফল্ট, অ্যাডমিন বদলাতে পারে) / ৩০ কয়েন / VIP — সার্ভার থেকে সিঙ্ক হয়
            let unlockState = {unlocked: false, n: 0, target: 4, vip: false, coins: 0, busy: false, ads_allowed: false, price: 10, all_price: 30, qcount: 1};
            /* 🛠 ফিক্স (মালিকের স্ক্রিনশট-১ — "আনলক করেও আবার লক দেখায়"): সেশন-আনলক সেট —
               এই সেশনে যে কোয়ালিটি আনলক হয়েছে (অ্যাড/কয়েন/ডেলিভারি) তার তালা সাথে সাথে খোলে;
               পেজে ফিরে এলে সার্ভারের ফ্রেশ অবস্থাও (unlocked_files/unlocked_movies) এই সেটে বসে —
               একবার আনলক = বাটন পারমানেন্ট 🔓, আর কখনো লক ফিরে আসবে না */
            let clientUnlockedFiles = new Set();
            function markFilesUnlocked(ids) {
                (ids || []).forEach(function(i) { if (i) clientUnlockedFiles.add(String(i)); });
                try { renderSeriesPage(seriesState.page || 1); } catch(e) {}
            }
            function bnNum(n) { return bnDigit(n); }
            async function loadUnlockState(m) {
                try {
                    let mid = detailMovieId(m); if (!mid || mid === 'undefined' || mid === 'null') return;
                    unlockState.movieId = mid;
                    const res = await fetch('/api/web/unlock/status', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({movie_id: mid, initData: INIT_DATA})});
                    const d = await res.json();
                    if (d && d.ok) {
                        unlockState.unlocked = !!d.unlocked; unlockState.vip = !!d.vip; unlockState.n = d.n || 0; unlockState.target = d.target || 4; unlockState.coins = d.coins || 0;
                        // 🆕 ১১শ রাউন্ড: কার্ড-রেন্ডারের নতুন ডাটা — অ্যাডস-অপশন ৩+ কোয়ালিটিতে (বা ম্যানুয়াল সুইচে), প্রতি-কোয়ালিটি কয়েন
                        unlockState.ads_allowed = !!d.ads_allowed; unlockState.price = d.price || 10; unlockState.all_price = d.all_price || 30; unlockState.qcount = d.qcount || 1;
                    }
                    else { unlockState.unlocked = isUserVip; }  // API ফেইল করলে VIP-এর কমপক্ষে আনলক থাকবে
                } catch(e) { if (typeof isUserVip !== 'undefined') unlockState.unlocked = isUserVip; }
                renderUnlockZone();
            }
            function renderUnlockZone() {
                let z = document.getElementById('unlockZone'); if (!z) return;
                if (unlockState.unlocked) {
                    z.innerHTML = `<div class="unlock-banner unlocked"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2"/><path d="M7 11V7a5 5 0 0 1 9.9-1"/></svg> <span>${unlockState.vip ? '👑 VIP — সব কোয়ালিটি আনলকড (অ্যাড-ফ্রি)' : '✅ সব কোয়ালিটি আনলকড — এখন যেকোনোটা ডাউনলোড করুন!'}</span></div>`;
                    renderSeriesPage(seriesState.page || 1);
                    return;
                }
                // 🆕 মালিকের ১১শ রাউন্ড (স্ক্রিনশট-২): ১-২ কোয়ালিটির মুভিতে অ্যাডস-আনলক কার্ড **দেখাবেই না** —
                // কোয়ালিটি ক্লিক করলেই প্রতি-কোয়ালিটি মোডাল (🪙 প্রতি-কোয়ালিটি কয়েন + 👥 বন্ধু-শেয়ার + অ্যাডস যদি চালু)
                if (!unlockState.ads_allowed) {
                    z.innerHTML = `<div class="unlock-banner">
                        <div class="unlock-head">🪙 প্রতিটা কোয়ালিটি আলাদাভাবে আনলক করুন</div>
                        <div class="unlock-sub">কোয়ালিটি বাটনে ক্লিক করলেই: 🪙 ${bnNum(unlockState.price || 10)} কয়েন / কোয়ালিটি • 👥 বন্ধু-শেয়ারে ফ্রি • 💎 VIP সবসময় আনলকড</div>
                    </div>`;
                    renderSeriesPage(seriesState.page || 1);
                    return;
                }
                let pct = Math.min(100, Math.round(unlockState.n / unlockState.target * 100));
                z.innerHTML = `<div class="unlock-banner">
                    <div class="unlock-head"><svg viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="11" width="18" height="11" rx="2"/><rect x="7" y="11" width="10" height="11" rx="1" fill="none"/><path d="M7 11V7a5 5 0 0 1 10 0v4"/></svg> <b>${bnNum(unlockState.target)}টি অ্যাড দেখে সব কোয়ালিটি আনলক (${bnNum(unlockState.n)}/${bnNum(unlockState.target)})</b></div>
                    <div class="unlock-bar"><div class="unlock-fill" style="width:${pct}%"></div></div>
                    <div class="unlock-btns">
                        <button class="unlock-ad-btn" id="unlockAdBtn" onclick="watchUnlockAd()" ${unlockState.busy ? 'disabled' : ''}>${unlockState.busy ? '⏳ অ্যাড দেখা চলছে...' : '▶ অ্যাড কাউন্ট ' + bnNum((unlockState.n || 0) + 1) + ' দেখুন (১০ সেকেন্ড)'}</button>
                        <button class="unlock-coin-btn" onclick="unlockWithCoins()">🪙 ${bnNum(unlockState.all_price || 30)} কয়েন সব কোয়ালিটি</button>
                    </div>
                    <div class="unlock-sub">💎 VIP হলে সবসময় আনলকড — কোনো অ্যাড লাগবে না। আনলক ২৪ ঘণ্টা পর্যন্ত ফ্রি!</div>
                </div>`;
            }
            // ▶ সব-আনলক অ্যাড — 🆕 ১১শ রাউন্ড (স্ক্রিনশট-৩): ব্লাইন্ড ১০-সেকেন্ড টাইমার বাদ; এখন
            // সার্ভার-গেট (flow=unlock_all) + away-টাইম কাউন্টডাউন — আগে ফিরে এলে
            // "আপনি X সেকেন্ড দেখেছেন, পুরো ১০ সেকেন্ড দেখতে হবে" বার্তা + আবার দেখা। বাইপাস বন্ধ।
            /* ▶ সব-আনলক অ্যাড — 🆕 ২১শ রাউন্ড (মালিকের স্ক্রিনশট-৩ হুকুম — পুরনো "ক্লিকেই কাউন্ট"
               নিয়ম বাতিল): **ক্লিক করলেই আগে বিজ্ঞাপন খুলবে** (মনিটেক অথবা ডাইরেক্ট লিঙ্ক —
               র‍্যান্ডম রোটেশন) → অ্যাড **পুরো দেখা শেষ হলেই** কাউন্ট বাড়বে → সাথে সাথে পপআপ:
               "✅ আপনি সফলভাবে ১ম অ্যাড কমপ্লিট করেছেন! এখন দয়া করে ২য় টা কমপ্লিট করুন।"
               → শেষ (৪র্থ) অ্যাড শেষ হলে: "🎉 সুখবর! আপনি সবকিছু সফলভাবে করে ফেলেছেন — আমাদের
               সব ডাউনলোড কোয়ালিটি আপনার জন্য সম্পূর্ণ ফ্রি হয়ে গেছে!" — পপআপ ~৩ সেকেন্ড থেকে
               নিজে নিজেই বন্ধ হবে, তখনই সব কোয়ালিটির তালা খুলে যাবে। কাউন্ট এখন আর ক্লিকে
               বাড়ে না — শুধু সত্যিকারের অ্যাড দেখা শেষ হলেই বাড়ে (সার্ভার গেট-যাচাইসহ)। */
            function watchUnlockAd() {
                if (unlockState.busy) return;
                unlockState.busy = true; renderUnlockZone();
                const isAdult = !!activeIsAdult;
                (async function() {
                    /* ১) বিজ্ঞাপন আগে: মনিটেক (in-app rewarded) অথবা ডাইরেক্ট লিঙ্ক — ৫০/৫০ মিক্স রোটেশন।
                       🔞 অ্যাডাল্টে মনিটেক নেই — সবসময় অ্যাডাল্ট পুল (মালিকের কঠোর নিয়ম, অক্ষত)। */
                    if (!isAdult && monetagState.enabled && ((monetagState.codes || []).length || (monetagState.links || []).length) && Math.random() < 0.5) {
                        try {
                            const _how = await runMonetagRewarded('unlock_all', String(unlockState.movieId || ''), false);
                            /* মনিটেক rewarded-অ্যাড পুরো চলেছে (SDK-প্রমিস বা মনিটেক-লিঙ্ক-গেট) → এখনই কাউন্ট;
                               মনিটেক-লিঙ্ক গেট হলে ভেরিফাইড gate_id-ও সার্ভারে যাবে (২২শ রাউন্ড ফিক্স) */
                            unlockState.busy = false;
                            await unlockAllCount(String(unlockState.movieId || ''), (_how && _how.gate_id) || '');
                            return;
                        } catch(eM) { /* মনিটেক চলেনি → ডাইরেক্ট-লিঙ্ক গেট */ }
                    }
                    /* ২) ডাইরেক্ট-লিঙ্ক গেট (old-সেম মোডাল): খুললেই "বিজ্ঞাপন খুলুন" বাটন —
                       অ্যাড দেখা শেষ হয়ে অ্যাপে ফিরলে autoSendAfterAd/unlock_count শাখা কাউন্ট বসাবে */
                    activeFileId = String(unlockState.movieId || ''); activeIsAdult = isAdult;
                    adGatePurpose = 'unlock_count';
                    unlockState.busy = false; renderUnlockZone();
                    resetAdModal();
                    /* 🆕 ২২শ রাউন্ড: adSkipMonetagRoll — এই ক্লিকে রোটেশন-সিদ্ধান্ত (মনিটেক/ডাইরেক্ট) হয়ে গেছে,
                       তাই adModal-এর "বিজ্ঞাপন খুলুন" ক্লিকে আর দ্বিতীয়বার মনিটেক-রোল হবে না। আগে এখানে
                       ও openAdLink-এ দুইবার রোল হত (ডাবল-রোল) → মনিটেকই ~৭৫-১০০% সময় আসত —
                       মালিকের "সবসময় মনিটেক অ্যাড আসতেছে, ডাইরেক্ট লিঙ্ক আসতেছে না" সমস্যার মূল কারণ। */
                    adSkipMonetagRoll = true;
                    document.getElementById('adModal').style.display = 'flex';
                })();
            }
            /* 🆕 ২১শ রাউন্ড: অ্যাড-কাউন্ট এখন অ্যাড দেখা শেষ হলেই বসে — gate_id থাকলে সার্ভার
               verified-গেট যাচাই করে (ডাইরেক্ট লিঙ্ক), মনিটেকে SDK-প্রমিস-ই প্রমাণ। প্রতি ধাপে
               পপআপ: মাঝের ধাপ = "সফলভাবে N নম্বর কমপ্লিট — এখন N+১ কমপ্লিট করুন"; শেষ ধাপ =
               সুখবর-পপআপ (৩ সেকেন্ড অটো-ক্লোজ) + সব কোয়ালিটির তালা খোলা। */
            async function unlockAllCount(mId, gateId) {
                try {
                    const res = await fetch('/api/web/unlock/ad', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({movie_id: mId || unlockState.movieId, gate_id: gateId || '', initData: INIT_DATA})});
                    const d = await res.json();
                    if (d && d.ok) {
                        unlockState.n = d.n; unlockState.target = d.target;
                        if (d.unlocked) {
                            unlockState.unlocked = true; unlockState.busy = false;
                            try { markFilesUnlocked((activeDetailMovie.files || []).map(function(f) { return f.id; })); } catch(eM) {}
                            renderUnlockZone();
                            /* 🎉 মালিকের লেখা হুবহু — পপআপ ৩ সেকেন্ড থেকে নিজে বন্ধ, তখনই সব তালা খোলা */
                            showAdDonePopup('🎊 <b>সুখবর!</b> আপনি সবকিছু সফলভাবে করে ফেলেছেন! আমাদের সব ডাউনলোড কোয়ালিটি আপনার জন্য <b>সম্পূর্ণ ফ্রি</b> হয়ে গেছে — এখন আনলক করে ফাইল নিন!', null, 3000);
                            return;
                        }
                        renderUnlockZone();  // কাউন্ট এখনই বাড়ে (১/৪ → ২/৪)
                        showAdDonePopup('✅ আপনি সফলভাবে <b>' + bnNum(d.n) + ((d.n === 1) ? 'ম' : 'য়') + '</b> অ্যাড কমপ্লিট করেছেন! এখন দয়া করে <b>' + bnNum(d.n + 1) + ' নম্বর</b> অ্যাডটা কমপ্লিট করুন।', null, 3000);
                    } else {
                        unlockState.busy = false; renderUnlockZone();
                        showPulldown('⚠️ কাউন্ট হয়নি — ' + ((d && d.msg === 'wait') ? ('আবার ' + bnNum(d.remain || 0) + ' সেকেন্ড পরে চেষ্টা করুন') : 'আবার চেষ্টা করুন'), 'info');
                    }
                } catch(e) { unlockState.busy = false; renderUnlockZone(); showPulldown('⚠️ নেটওয়ার্ক সমস্যা — আবার চেষ্টা করুন', 'info'); }
            }
            // 🪙 ৩০ কয়েনে সাথে সাথে সব কোয়ালিটি আনলক (অ্যাটমিক — সার্ভার কয়েন কাটে)
            async function unlockWithCoins() {
                try {
                    const res = await fetch('/api/web/unlock/coins', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({movie_id: unlockState.movieId, initData: INIT_DATA})});
                    const d = await res.json();
                    if (d && d.ok) {
                        unlockState.unlocked = true; unlockState.coins = d.coins;
                        if (typeof coinState !== 'undefined' && typeof d.coins === 'number') coinState.coins = d.coins;
                        const hb = document.getElementById('hdrCoinBal'); if (hb) hb.innerText = d.coins || 0;
                        try { markFilesUnlocked((activeDetailMovie.files || []).map(function(f) { return f.id; })); } catch(eM) {}
                        /* 🆕 ২১শ রাউন্ড: বড় সাকসেস-পপআপ (৩ সে) — তালা এই মুহূর্তেই খোলা, ফাইল সাথে সাথে */
                        showAdDonePopup('🎉 ' + bnNum(d.price || 0) + ' কয়েন খরচ হয়েছে — <b>সব কোয়ালিটি আনলক</b>!<br>ফাইলগুলো এখনই বটে পাঠানো হচ্ছে...', null, 3000);
                        renderUnlockZone();
                        /* 🛠 মালিকের নিয়ম: কয়েন দিতেই সাথে সাথে ফাইল — সব কোয়ালিটি সিরিয়াল ডেলিভারি */
                        sendFileRequest(unlockState.movieId, true);
                    } else {
                        showToast(d && d.msg === 'coins' ? '🪙 যথেষ্ট কয়েন নেই — বোনাস/রেফার করে কয়েন জমান!' : '⚠️ আনলক করা যায়নি, আবার চেষ্টা করুন', false);
                    }
                } catch(e) { showToast('⚠️ নেটওয়ার্ক সমস্যা — আবার চেষ্টা করুন', false); }
            }
            // 🔇 সাউন্ড-সমাধান মোডাল
            function openSoundHelp() { document.getElementById('soundHelpModal').style.display = 'flex'; }
            // 📖 AI গল্প-রিভিউ (বাংলা/English টগল — সার্ভারে ক্যাশ, একবারই জেনারেট হয়)
            let aiStoryOpen = false; let aiStoryLoading = false;
            /* 🆕 মালিকের ১৪শ রাউন্ড (স্ক্রিনশট-৭): গল্প **ডিফল্ট বাংলা** (TMDB-তে bn না-থাকলে সার্ভার-ই
               English→বাংলা অনুবাদ করে সেভ করে); এক-ক্লিকে 🌐 English ↔ 🇧🇩 বাংলা টগল — দুটোই থাকবে */
            let aiStoryLang = 'bn'; let aiStoryData = null;
            function toggleAiStory() {
                aiStoryOpen = !aiStoryOpen;
                document.getElementById('aiStoryBody').style.display = aiStoryOpen ? 'block' : 'none';
                document.getElementById('aiStoryBtn').innerText = aiStoryOpen ? '✕ বন্ধ করুন' : '✨ দেখুন';
                if (aiStoryOpen) loadAiStory();
            }
            function renderAiStoryBody() {
                const body = document.getElementById('aiStoryBody');
                const d = aiStoryData;
                const tgBtn = document.getElementById('aiStoryLangBtn');
                if (!d) return;
                if (tgBtn) tgBtn.style.display = (d.bn && d.en) ? 'inline-block' : 'none';  // দুটো থাকলেই টগল
                let h = '';
                if (aiStoryLang === 'bn' && d.bn) {
                    h += '<div><div style="font-size:11px; font-weight:900; color:#C4B5FD; margin-bottom:5px;">🇧🇩 বাংলায় গল্পটা</div><p style="margin:0; line-height:1.7;">' + d.bn.replace(/\\n/g, '<br>') + '</p></div>';
                    if (tgBtn) tgBtn.innerText = '🌐 English';
                } else if (d.en) {
                    h += '<div><div style="font-size:11px; font-weight:900; color:#93C5FD; margin-bottom:5px;">🇬🇧 In English</div><p style="margin:0; line-height:1.7;">' + d.en.replace(/\\n/g, '<br>') + '</p></div>';
                    if (tgBtn) tgBtn.innerText = '🇧🇩 বাংলা';
                } else {
                    h += '<div><div style="font-size:11px; font-weight:900; color:#C4B5FD; margin-bottom:5px;">🇧🇩 বাংলায় গল্পটা</div><p style="margin:0; line-height:1.7;">' + (d.bn || '').replace(/\\n/g, '<br>') + '</p></div>';
                }
                body.innerHTML = h;
            }
            function aiStoryToggleLang() {
                aiStoryLang = (aiStoryLang === 'bn') ? 'en' : 'bn';
                renderAiStoryBody();
            }
            async function loadAiStory() {
                if (aiStoryLoading) return;
                let body = document.getElementById('aiStoryBody');
                aiStoryLoading = true;
                aiStoryData = null; aiStoryLang = 'bn';  // 🆕 প্রতিবার খোলায় ডিফল্ট বাংলা
                body.innerHTML = '<div class="ai-story-loading">📖 গল্পটা আনা হচ্ছে...</div>';
                try {
                    // 🆕 ১২শ রাউন্ড: AI-রিভিউ বাদ — TMDB অফিসিয়াল সামারি; 🆕 ১৪শ রাউন্ড: ডিফল্ট বাংলা + টগল
                    const res = await fetch('/api/web/movie/story', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({movie_id: unlockState.movieId || detailMovieId(activeDetailMovie)})});
                    const d = await res.json();
                    if (d && d.ok && !d.empty && (d.bn || d.en)) {
                        aiStoryData = d;
                        renderAiStoryBody();
                    } else if (d && d.ok && d.empty) {
                        body.innerHTML = '<div class="ai-story-loading">📖 এই মুভির গল্প এখনো TMDB-তে যোগ হয়নি — শীঘ্রই আসবে!</div>';
                    } else body.innerHTML = '<div class="ai-story-loading">⚠️ গল্পটা আনা যায়নি — একটু পরে চেষ্টা করুন</div>';
                } catch(e) { body.innerHTML = '<div class="ai-story-loading">⚠️ নেটওয়ার্ক সমস্যা — একটু পরে চেষ্টা করুন</div>'; }
                aiStoryLoading = false;
            }
            /* 🆕 মালিকের ১৫শ রাউন্ড: আগে-ফেরার সতর্কতা এখন হুবহু আগের (রিপো) সিস্টেম — টেলিগ্রাম-টোস্ট
               (tg.showAlert) + সতর্ক-বার্তা মোডাল খোলা থাকবে; আলাদা সতর্ক-পেজ-মোডাল সরিয়ে দেওয়া হয়েছে */
            /* ═══ 🆕 মালিকের ১১শ রাউন্ড: মনিটেক-গেট + ডাইরেক্ট-লিঙ্ক গেট (দুই আলাদা গেট) +
               প্রতি-কোয়ালিটি আনলক-মোডাল + বন্ধু-শেয়ার আনলক + বিজ্ঞাপন-দেখে-কয়েন ═══ */
            let monetagState = { enabled: false, codes: [], links: [], loaded: false };
            let qState = null; let activeQFile = null;
            let adMonetagFlow = false;  // 🆕 মনিটেক-ফ্লো ফ্ল্যাগ: old-সতর্কতা-মোডাল → ইন-অ্যাপ অ্যাড → ফাইল
            let adSkipMonetagRoll = false;  // 🆕 ২২শ রাউন্ড: রোটেশন-সিদ্ধান্ত একবারই — এই ক্লিকে মনিটেক হয়ে গেলে/বাদ গেলে adModal-এ আর দ্বিতীয় রোল নয় (ডাবল-রোল লুপ বন্ধ)
            let adGate = { timer: null, awayMs: 0, awayStart: null, gateId: '', link: '', wait: 10, cb: null, flow: 'file_unlock', movieId: '', running: false, pool: '' };
            async function loadMonetag() {
                if (monetagState.loaded) return;
                monetagState.loaded = true;
                try {
                    const res = await fetch('/api/web/ads/monetag', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({initData: INIT_DATA})});
                    const d = await res.json();
                    if (d && d.ok) {
                        monetagState.enabled = !!d.enabled; monetagState.codes = d.codes || []; monetagState.links = d.links || [];
                        monetagState.codes.forEach(function(c) { injectMonetagTag(c.tag); });  // SDK ট্যাগ একবারই ইনজেক্ট → show_<zone>() গ্লোবাল হয়
                    }
                } catch(e) {}
            }
            function injectMonetagTag(tag) {
                try {
                    const tmp = document.createElement('div'); tmp.innerHTML = tag;
                    Array.from(tmp.querySelectorAll('script')).forEach(function(s) {
                        const sc = document.createElement('script');
                        Array.from(s.attributes).forEach(function(a) { sc.setAttribute(a.name, a.value); });
                        document.head.appendChild(sc);
                    });
                } catch(e) {}
            }
            // 🎲 মনিটেক রোটেশন: কোড (show_<zone>()) + মনিটেক ডাইরেক্ট লিঙ্ক — সবাই এক পুলে, র‍্যান্ডম পিক
            function pickMonetag() {
                const pool = [];
                monetagState.codes.forEach(function(c) { pool.push({type:'code', zone:c.zone}); });
                monetagState.links.forEach(function(u) { pool.push({type:'link', url:u}); });
                if (!pool.length) return null;
                return pool[Math.floor(Math.random() * pool.length)];
            }
            // 📺 মনিটেক rewarded-interstitial (মালিকের দেওয়া কোড): SDK-প্রমিস রিজলভ = পুরো অ্যাড দেখা নিশ্চিত
            // রিটার্ন: {how:'code'} বা {how:'direct', gate_id} — লিঙ্ক পড়লে ডাইরেক্ট-গেটেই যায়
            function runMonetagRewarded(flow, movieId, adult) {
                return new Promise(function(resolve, reject) {
                    // 🔞 অ্যাডাল্ট কনটেন্টে মনিটেক চলবে না (মনিটেক অ্যাডাল্ট অ্যাড দেয় না) — কলার অ্যাডাল্ট-পুল ব্যবহার করবে
                    if (adult) { reject('adult'); return; }
                    if (!monetagState.enabled) { reject('no_ad'); return; }
                    /* 🆕 ১৩শ রাউন্ড ফুল-ল্যাডার (আগে একটা এন্ট্রি ভালো না পেলেই মরত — "মনিটেক টোটালি
                       কাজ করতেছে না" তার মূল কারণ): সব SDK-কোড ক্রমে চেষ্টা → কেউ না চললে মনিটেক
                       লিঙ্ক-পুল (pool='monetag' ভেরিফাইড গেট) → কেউ না হলে reject (কলার নরমাল
                       ডাইরেক্ট-গেটে ফলব্যাক করবে) — মনিটেক কখনো আটকায় না */
                    const codes = (monetagState.codes || []).filter(function(c) { const fn = window['show_' + c.zone]; return fn && typeof fn === 'function'; });
                    const links = (monetagState.links || []).filter(function(l) { return l && String(l).indexOf('http') === 0; });
                    let _i = 0;
                    /* 🆕 ২২শ রাউন্ড (মালিকের স্ক্রিনশট-১/৩ হুকুম — "মনিটেক অ্যাড শেষ করে Continue চাপলেও
                       সতর্কতা-পেজে চলে যেত"): ২১শ রাউন্ডের ১২-সেকেন্ড টাইমআউট অ্যাড চলার মাঝপথেই কেটে
                       দিত → ইউজার পুরো মনিটেক-অ্যাড দেখে Continue চাপলেও সেটা বাতিল হয়ে সতর্কতা-মোডালে
                       ফিরে যেত। এখন স্মার্ট-অপেক্ষা:
                       • iframe-ডিটেক্টর — show_() কলের পর নতুন iframe এলেই বোঝা যায় অ্যাড দেখা দিয়েছে;
                       • অ্যাড দেখা দিলে প্রমিস settle (Continue-ক্লিক) পর্যন্ত সর্বোচ্চ ৪ মিনিট অপেক্ষা;
                       • ১০+ সেকেন্ড অ্যাড দেখা হয়ে ওভারলে বন্ধ হয়ে গেলেও প্রমিস ঝুলে থাকলে ১.৫ সে-র
                         গ্রেসে সফল ধরা হয় (Continue-র পর কিছু মোবাইলে SDK-প্রমিস থামেই না);
                       • অ্যাড দেখা দিলে না (ইনভেন্টরি নেই) → ১২ সে-তে পরের কোড → মনিটেক লিঙ্ক →
                         সাধারণ ডাইরেক্ট গেট — কেউ খালি-হাতে আটকে থাকবে না (২১শ রাউন্ডের ফিক্স অক্ষত)। */
                    function _adIframeCount() { try { return document.querySelectorAll('iframe').length; } catch(e) { return 0; } }
                    function tryCode() {
                        if (_i >= codes.length) { tryLink(); return; }
                        const fn = window['show_' + codes[_i].zone]; _i++;
                        let settled = false, _poll = null, _shortTo = null, _longTo = null, _graceTo = null;
                        const _cleanup = function() { try { if (_poll) { clearInterval(_poll); _poll = null; } if (_shortTo) { clearTimeout(_shortTo); _shortTo = null; } if (_longTo) { clearTimeout(_longTo); _longTo = null; } if (_graceTo) { clearTimeout(_graceTo); _graceTo = null; } } catch(e) {} };
                        const _base = _adIframeCount();
                        let adSeen = false, adSeenAt = 0;
                        _poll = setInterval(function() {
                            if (settled) { clearInterval(_poll); _poll = null; return; }
                            const _n = _adIframeCount();
                            if (!adSeen && _n > _base) { adSeen = true; adSeenAt = Date.now(); }
                            if (_graceTo && _n > _base) { clearTimeout(_graceTo); _graceTo = null; }  // অ্যাড আবার দেখা দিলে গ্রেস বাতিল
                            /* অ্যাড-ওভারলে বন্ধ (iframe বেসলাইনে ফিরল) + মাত্র ১০+ সে দেখা হয়েছে, প্রমিস ঝুলে → Continue শেষ ধরা হলো */
                            if (adSeen && !_graceTo && _n <= _base && (Date.now() - adSeenAt) >= 10000) {
                                _graceTo = setTimeout(function() {
                                    if (!settled) { settled = true; _cleanup(); resolve({how: 'code'}); }
                                }, 1500);
                            }
                        }, 300);
                        _shortTo = setTimeout(function() {
                            if (settled) return;
                            if (!adSeen) { settled = true; _cleanup(); tryCode(); return; }  // অ্যাড আসেনি (ইনভেন্টরি নেই) → পরের টার্গেট
                            _longTo = setTimeout(function() { if (!settled) { settled = true; _cleanup(); tryCode(); } }, 240000);  // অ্যাড চলছে → Continue/settle পর্যন্ত অপেক্ষা
                        }, 12000);
                        try {
                            Promise.resolve(fn()).then(
                                function() { if (!settled) { settled = true; _cleanup(); resolve({how: 'code'}); } },
                                function() { if (!settled) { settled = true; _cleanup(); tryCode(); } }
                            );
                        } catch(e) { if (!settled) { settled = true; _cleanup(); tryCode(); } }
                    }
                    function tryLink() {
                        if (!links.length) { reject('no_ad'); return; }
                        runDirectAdGate(flow || 'file_unlock', movieId || '', function(ok, gateId) {
                            if (ok) { resolve({how: 'direct', gate_id: gateId}); return; }
                            /* 🆕 ২২শ রাউন্ড: গেট ফেল/বাতিল → গেট-মোডাল পরিষ্কার বন্ধ, তারপর কলারের
                               ফলব্যাক (সাধারণ ডাইরেক্ট গেট) — দুই মোডাল একসাথে ঝুলবে না */
                            try { document.getElementById('adGateModal').style.display = 'none'; } catch(eAb) {}
                            reject('early');
                        }, 'monetag');
                    }
                    if (codes.length) tryCode(); else tryLink();
                });
            }
            /* ▶ ডাইরেক্ট-লিঙ্ক গেট (স্ক্রিনশট-৩ নতুন ডিজাইন): সার্ভার-গেট + away-টাইম কাউন্টডাউন;
               ⏰ আগে ফিরে এলে সার্ভার-হিসাবের বার্তা: "পুরোপুরি দেখা হয়নি — X সেকেন্ড বাকি, আবার ক্লিক করুন"
               — আগের ব্লাইন্ড-টাইমার সিস্টেম বাদ; সার্ভারেও কঠোর away-হিসাব (বাইপাস অসম্ভব) */
            function runDirectAdGate(flow, movieId, cb, pool) {
                adGate.flow = flow || 'file_unlock'; adGate.movieId = movieId || ''; adGate.cb = cb; adGate.pool = pool || '';
                adGate.awayMs = 0; adGate.awayStart = null; adGate.gateId = ''; adGate.running = true;
                document.getElementById('adGateMsg').innerHTML = 'গেট প্রস্তুত হচ্ছে...';
                document.getElementById('adGateBtn').style.display = 'none';
                document.getElementById('adGateModal').style.display = 'flex';
                adGateBegin_();
            }
            async function adGateBegin_() {
                document.getElementById('adGateBtn').style.display = 'none';
                document.getElementById('adGateMsg').innerHTML = 'গেট প্রস্তুত হচ্ছে...';
                try {
                    const res = await fetch('/api/ad/start', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({initData: INIT_DATA, movieId: String(adGate.movieId || activeFileId || ''), adult: !!activeIsAdult, flow: adGate.flow, pool: adGate.pool || ''})});
                    const g = await res.json();
                    if (!g || !g.ok || !g.link) {
                        adGate.running = false;
                        document.getElementById('adGateMsg').innerHTML = g && g.msg === 'rate' ? '⚠️ অনেকবার চেষ্টা — একটু পরে আবার করুন!' : '⚠️ অ্যাড-লিংক পাওয়া যায়নি — অ্যাডমিন প্যানেলে ডাইরেক্ট লিঙ্ক যোগ করা আছে কি না দেখুন।';
                        document.getElementById('adGateBtn').style.display = 'flex'; document.getElementById('adGateBtn').innerHTML = '🔁 আবার চেষ্টা করুন';
                        return;
                    }
                    adGate.gateId = g.gate_id; adGate.link = g.link; adGate.wait = g.wait || 10;
                    /* 🆕 ১৩শ রাউন্ড: গেট localStorage-এ সেভ — টেলিগ্রামের ইন-অ্যাপ ব্রাউজারে অ্যাড খুললে
                       মিনি-অ্যাপ রিলোড হয়ে গেলেও ফিরে এসে অটোমেটিক ভেরিফাই/ডেলিভারি হবে */
                    try { localStorage.setItem('mb_adgate_pend', JSON.stringify({g: g.gate_id, f: adGate.flow, m: adGate.movieId || '', w: adGate.wait, t: Date.now()})); } catch(e) {}
                    adGateOpen_();
                } catch(e) { adGate.running = false; document.getElementById('adGateMsg').innerHTML = '⚠️ নেটওয়ার্ক সমস্যা — আবার চেষ্টা করুন।'; document.getElementById('adGateBtn').style.display = 'flex'; }
            }
            function adGateOpen_() {
                try { tg.openLink(adGate.link); } catch(e) { try { window.open(adGate.link, '_blank'); } catch(e2) {} }
                document.getElementById('adGateMsg').innerHTML = 'লিঙ্কে ক্লিক করে বিজ্ঞাপনটি দেখুন এবং কমপক্ষে <b>' + bnNum(adGate.wait) + ' সেকেন্ড</b> অ্যাড পেজে থাকুন — সময় শেষ না হয়ে ফিরে এলে আনলক অটোমেটিক প্রদান হবে না। ⚠️ সময়ের আগে ফিরে এলে আবার শুরু থেকে দেখতে হবে।';
                adGate.awayStart = Date.now();
                try { fetch('/api/ad/beat', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({gateId: adGate.gateId, initData: INIT_DATA, phase: 'away'}), keepalive: true}).catch(function(){}); } catch(e) {}
                if (adGate.timer) clearInterval(adGate.timer);
                adGate.timer = setInterval(adGateTick_, 250);
            }
            function adGateWatchedMs_() { return adGate.awayMs + (adGate.awayStart !== null ? (Date.now() - adGate.awayStart) : 0); }
            function adGateTick_() {
                if (!adGate.running) return;
                const hidden = document.hidden || document.visibilityState === 'hidden';
                if (hidden && adGate.awayStart === null) {
                    adGate.awayStart = Date.now();
                    try { fetch('/api/ad/beat', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({gateId: adGate.gateId, initData: INIT_DATA, phase: 'away'}), keepalive: true}).catch(function(){}); } catch(e) {}
                }
                if (!hidden && adGate.awayStart !== null) {
                    adGate.awayMs += (Date.now() - adGate.awayStart); adGate.awayStart = null;
                    try { fetch('/api/ad/beat', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({gateId: adGate.gateId, initData: INIT_DATA, phase: 'back'}), keepalive: true}).catch(function(){}); } catch(e) {}
                    adGateBackEarly_(); return;
                }
                const remain = Math.max(0, adGate.wait * 1000 - adGateWatchedMs_());
                if (remain <= 0) adGateVerify_();
            }
            function adGateBackEarly_() {
                /* 🆕 মালিকের ১৩শ রাউন্ড: ফিরতেই সরাসরি **সার্ভার-ভেরিফাই** — সার্ভারের আসল সময় যথেষ্ট
                   হলেই পাস (আগে ক্লায়েন্ট away-টাইম ভরসায় ভুয়া শূন্য-সেকেন্ড মেসেজ দেখাত)।
                   সত্যিই কম হলে adGateVerify_ সার্ভার-হিসাবের বাকি সময়সহ সতর্ক-মেসেজ দেখাবে। */
                adGateVerify_();
            }
            async function adGateVerify_() {
                if (adGate.timer) { clearInterval(adGate.timer); adGate.timer = null; }
                try {
                    const res = await fetch('/api/ad/verify', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({gateId: adGate.gateId, initData: INIT_DATA})});
                    const d = await res.json();
                    if (d && d.ok && d.done) {
                        try { localStorage.removeItem('mb_adgate_pend'); } catch(e4) {}
                        adGate.running = false;
                        document.getElementById('adGateMsg').innerHTML = '✅ <b style="color:#4ADE80;">অ্যাড সম্পন্ন!</b>';
                        const cb = adGate.cb; adGate.cb = null;
                        setTimeout(function() { document.getElementById('adGateModal').style.display = 'none'; }, 350);
                        if (cb) cb(true, adGate.gateId);
                    } else {
                        /* 🆕 ১৫শ রাউন্ড: হুবহু আগের (রিপো) স্টাইল — সতর্ক-টোস্ট + সতর্ক-বার্তা মোডাল খোলা + বাটন ফেরত */
                        const _rem = (d && typeof d.remain === 'number') ? d.remain : adGate.wait;
                        if (d && d.ok === false && d.msg && d.msg !== 'wait') {
                            document.getElementById('adGateMsg').innerHTML = '⚠️ গেট-যাচাই হয়নি — দয়া করে আবার বিজ্ঞাপনে ক্লিক করে পুরোটা দেখুন।';
                            tg.showAlert('⚠️ যাচাই করা গেল না — আবার অ্যাড খুলে চেষ্টা করুন।');
                        } else {
                            document.getElementById('adGateMsg').innerHTML = '⚠️ আপনি বিজ্ঞাপনটা পুরোপুরি ' + bnNum(adGate.wait) + ' সেকেন্ড দেখেননি! সার্ভার-হিসাবে আর ' + bnNum(_rem) + ' সেকেন্ড বাকি ছিল — আবার অ্যাড খুলে দেখুন।';
                            tg.showAlert('⚠️ আপনি সময়ের আগেই ফিরে এসেছেন! বিজ্ঞাপন পুরো ' + bnNum(adGate.wait) + ' সেকেন্ড থাকতে হবে। (' + bnNum(_rem) + 's বাকি ছিল) — আবার অ্যাড খুলে দেখুন।');
                        }
                        document.getElementById('adGateBtn').style.display = 'flex';
                        document.getElementById('adGateBtn').innerHTML = 'বিজ্ঞাপন খুলুন';
                        adGate.running = false; adGate.gateId = '';
                        try { localStorage.removeItem('mb_adgate_pend'); } catch(e2) {}
                    }
                } catch(e) { adGate.running = false; document.getElementById('adGateMsg').innerHTML = '⚠️ নেটওয়ার্ক সমস্যা — আবার চেষ্টা করুন।'; document.getElementById('adGateBtn').style.display = 'flex'; }
            }
            function adGateAbort() {
                adGate.running = false;
                if (adGate.timer) { clearInterval(adGate.timer); adGate.timer = null; }
                if (adGate.gateId) { try { fetch('/api/ad/abort', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({gateId: adGate.gateId, initData: INIT_DATA}), keepalive: true}).catch(function(){}); } catch(e) {} }
                const _cb = adGate.cb; adGate.gateId = ''; adGate.cb = null;
                try { localStorage.removeItem('mb_adgate_pend'); } catch(e2) {}
                document.getElementById('adGateModal').style.display = 'none';
                /* 🆕 ২২শ রাউন্ড: বাতিলেও বাইরের মনিটেক-প্রমিস settle হবে (cb(false)) — নাহলে
                   openAdLink-এর await চিরকাল ঝুলে থাকত (ইউজার বোতাম-হারিয়ে আটকে যেত) */
                if (_cb) { try { _cb(false, ''); } catch(e3) {} }
            }
            /* 🔒 প্রতি-কোয়ালিটি আনলক-মোডাল (স্ক্রিনশট-৬): অপশনগুলো কন্ডিশনাল —
               অ্যাডস (মনিটেক/ডাইরেক্ট) শুধু ৩+ কোয়ালিটি বা মালিকের সুইচে; বন্ধু-শেয়ার + কয়েন সবসময় */
            async function openQUnlock(fileId, qLabel, title, isAdult) {
                /* 🛠 ফিক্স: আগেই আনলক হয়ে থাকলে আনলক-মোডাল নয় — সরাসরি ফাইল ডেলিভারি */
                if (clientUnlockedFiles.has(String(fileId))) { sendFileRequest(fileId); return; }
                activeQFile = { id: fileId, label: qLabel || 'HD', adult: !!isAdult };
                document.getElementById('qUnlockSub').innerText = (title || '') + ' — Download ' + (qLabel || 'HD');
                document.getElementById('qUnlockOpts').innerHTML = '<div style="text-align:center; color:#64748b; padding:18px; font-size:12.5px;">লোড হচ্ছে...</div>';
                document.getElementById('qUnlockModal').style.display = 'flex';
                try {
                    const res = await fetch('/api/web/unlock/file/status', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({movie_id: fileId, initData: INIT_DATA})});
                    qState = await res.json();
                } catch(e) { qState = null; }
                renderQUnlockOpts();
            }
            function renderQUnlockOpts() {
                const box = document.getElementById('qUnlockOpts');
                if (!qState || !qState.ok) { box.innerHTML = '<div style="text-align:center; color:#64748b; padding:18px; font-size:12.5px;">⚠️ স্টেট আনা যায়নি — আবার চেষ্টা করুন</div>'; return; }
                if (qState.vip) { box.innerHTML = '<div style="text-align:center; color:#4ADE80; padding:14px; font-size:13.5px; font-weight:800;">👑 VIP — সব আনলকড, অ্যাড-ফ্রি!</div>'; return; }
                if (qState.file_unlocked || qState.all_unlocked) {
                    box.innerHTML = '<div style="text-align:center; color:#4ADE80; padding:14px; font-size:13.5px; font-weight:800;">✅ এই কোয়ালিটি আনলকড — খুলছে...</div>';
                    setTimeout(function() { closeModal('qUnlockModal'); sendFileRequest(activeQFile.id); }, 650);
                    return;
                }
                let h = '';
                // 🆕 ১২শ রাউন্ড: প্রতি-কোয়ালিটি মোডালে অ্যাডস-অপশন **সবসময়** থাকবে (গেট-সুইচ অনুযায়ী) —
                // ১-২ কোয়ালিটি হোক বা ৩+, দুটো অপশনই দেখাবে। 🔞 অ্যাডাল্টে মনিটেক নেই — শুধু অ্যাডাল্ট পুল।
                const _qAdult = !!(activeQFile && activeQFile.adult);
                if (!_qAdult && qState.monetag && qState.monetag.enabled) h += '<button class="q-opt" style="background:linear-gradient(90deg,#D946EF,#F43F5E);" onclick="qUnlockMonetag()">📺 বিজ্ঞাপন দেখে আনলক <small>(Monetag)</small></button>';
                if (qState.direct && qState.direct.enabled) h += '<button class="q-opt" style="background:linear-gradient(90deg,#0EA5E9,#6366F1);" onclick="qUnlockDirect()">🔗 বিজ্ঞাপন দেখে আনলক <small>(' + bnNum(10) + ' সেকেন্ড)</small></button>';
                h += '<button class="q-opt" style="background:linear-gradient(90deg,#059669,#10B981);" onclick="qUnlockFriend()">👥 বন্ধুকে শেয়ার করে ফ্রি আনলক</button>';
                h += '<button class="q-opt" style="background:linear-gradient(90deg,#F59E0B,#F97316);" onclick="qUnlockCoins()">🪙 ' + bnNum(qState.price || 10) + ' কয়েন দিয়ে আনলক</button>';
                box.innerHTML = h;
            }
            /* 🆕 ২১শ রাউন্ড (স্ক্রিনশট-৫/৬ ফিক্স): আনলক হলেই বড় পপআপ — মালিকের লেখা হুবহু:
               "✅ আপনি সফলভাবে কোয়ালিটি আনলক করছেন..." — পপআপ ২ সেকেন্ডে নিজে বন্ধ, তালা এই
               মুহূর্তেই খোলা (clientUnlockedFiles + রি-রেন্ডার), ফাইল সেন্ডিং সাথে সাথে চলবে। */
            function qMarkUnlocked(msg) {
                try { if (activeQFile && activeQFile.id) clientUnlockedFiles.add(String(activeQFile.id)); } catch(e) {}
                closeModal('qUnlockModal');
                try { renderSeriesPage(seriesState.page || 1); } catch(e) {}
                try { loadUnlockState(activeDetailMovie); } catch(e) {}
                showAdDonePopup(msg || '✅ আপনি সফলভাবে কোয়ালিটি আনলক করছেন — ফাইল পাঠানো হচ্ছে!', null, 2000);
            }
            async function qUnlockCoins() {
                try {
                    const res = await fetch('/api/web/unlock/file/coins', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({movie_id: activeQFile.id, initData: INIT_DATA})});
                    const d = await res.json();
                    if (d && d.ok) {
                        if (typeof coinState !== 'undefined' && typeof d.coins === 'number') coinState.coins = d.coins;
                        const hb = document.getElementById('hdrCoinBal'); if (hb) hb.innerText = d.coins || 0;
                        /* 🛠 মালিকের নিয়ম (২০শ রাউন্ড): কয়েন দিতেই **সাথে সাথে** সফল-মেসেজ + তালা খোলা +
                           "Sending File..." — ফাইল অটোমেটিক বটে চলে যাবে (আবার ক্লিক করতে হবে না) */
                        qMarkUnlocked('✅ আপনি সফলভাবে কোয়ালিটি আনলক করেছেন! ফাইল পাঠানো হচ্ছে...');
                        sendFileRequest(activeQFile.id, true);
                    } else showToast(d && d.msg === 'coins' ? '🪙 যথেষ্ট কয়েন নেই — বোনাস/রেফার/বিজ্ঞাপন দেখে কয়েন জমান!' : '⚠️ আনলক করা যায়নি, আবার চেষ্টা করুন', false);
                } catch(e) { showToast('⚠️ নেটওয়ার্ক সমস্যা', false); }
            }
            /* 🆕 ১৯শ রাউন্ড (মালিকের হুকুম — মনিটেক = ডাইরেক্ট-লিঙ্কের সেম সিস্টেম):
               অপশনে ক্লিক → old-সতর্কতা-মোডাল ("বিজ্ঞাপন দেখুন") → "📺 বিজ্ঞাপন দেখুন" ক্লিকে
               মিনি-অ্যাপের ভিতরেই মনিটেক-অ্যাড চলবে → শেষ করে বন্ধ করলে সাথে সাথে
               আনলক-সেভ + ফাইল ডেলিভারি — ডাউনলোড-বাটনগুলোর তালাও সাথে সাথে খুলে যাবে */
            function qUnlockMonetag() {
                activeFileId = String(activeQFile.id || ''); activeIsAdult = !!activeQFile.adult;
                adGatePurpose = 'file_q';
                resetAdModal();
                adMonetagFlow = true;
                document.getElementById('adStepText').innerHTML = 'নিচের বাটনে ক্লিক করলেই <b>এখানেই</b> বিজ্ঞাপন চলবে — বিজ্ঞাপন শেষ করে বন্ধ করলে সাথে সাথেই <b>আনলক + ফাইল</b> পেয়ে যাবেন!';
                document.getElementById('adClickBtn').innerText = '📺 বিজ্ঞাপন দেখুন';
                document.getElementById('adModal').style.display = 'flex';
            }
            function qUnlockDirect() {
                /* 🆕 ১৭শ রাউন্ড (মালিকের হুকুম: old সেম-টু-সেম): old-রিপোর adModal ফ্লো —
                   ⚠️ সতর্কতা! মোডাল + **"বিজ্ঞাপন খুলুন" বাটন সাথে সাথে** (কোনো লোডিং নেই) →
                   অ্যাড → সময় শেষে অ্যাপে ফিরতেই **অটোমেটিক আনলক সেভ + ফাইল সেন্ড** (autoSendAfterAd) */
                activeFileId = String(activeQFile.id || ''); activeIsAdult = !!activeQFile.adult;
                adGatePurpose = 'file_q';
                resetAdModal();
                document.getElementById('adModal').style.display = 'flex';
            }
            async function qUnlockFriend() {
                try {
                    const res = await fetch('/api/web/unlock/share/start', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({movie_id: activeQFile.id, initData: INIT_DATA})});
                    const d = await res.json();
                    if (!(d && d.ok)) { showToast('⚠️ লিঙ্ক বানানো যায়নি — আবার চেষ্টা করুন', false); return; }
                    try { if (navigator.clipboard) navigator.clipboard.writeText(d.link); } catch(e) {}
                    const shTxt = '🎬 আমার আনলক পেতে এই লিঙ্কে ক্লিক করে জয়েন করো — তারপর মুভিটা একসাথে দেখব!';
                    const shareUrl = 'https://t.me/share/url?url=' + encodeURIComponent(d.link) + '&text=' + encodeURIComponent(shTxt);
                    try { tg.openTelegramLink(shareUrl); } catch(e) { window.open(shareUrl, '_blank'); }
                    showToast('👥 লিঙ্ক কপি হয়েছে — বন্ধুকে পাঠান! সে নতুন হয়ে জয়েন করে দেখতে শুরু করলেই আপনার কোয়ালিটি ফ্রি আনলক হবে', true);
                    closeModal('qUnlockModal');
                } catch(e) { showToast('⚠️ নেটওয়ার্ক সমস্যা', false); }
            }
            /* 💰 বিজ্ঞাপন-দেখে-কয়েন (কয়েন-সেকশন, স্ক্রিনশট-৭): +৫ প্রতিবার, দিনে ৩ বার → ১২ ঘণ্টা কুলডাউন */
            let adcoinState = null;
            async function loadAdcoin() {
                try {
                    const res = await fetch('/api/web/coins/adstatus', {method:'POST', headers:{'Content-Type':'application/json'}, body: JSON.stringify({initData: INIT_DATA})});
                    adcoinState = await res.json();
                } catch(e) { adcoinState = null; }
                renderAdcoinRow();
            }
            function renderAdcoinRow() {
                const row = document.getElementById('adcoinRow');
                if (!row || !adcoinState || !adcoinState.ok) return;
                row.style.display = 'flex';
                const s = document.getElementById('adcoinSub'), slot = document.getElementById('adcoinSlot');
                if (adcoinState.can) {
                    s.innerHTML = 'প্রতিবার <b style="color:#FBBF24;">+' + bnNum(adcoinState.reward) + ' কয়েন</b> — আজ: ' + bnNum(adcoinState.n) + '/' + bnNum(adcoinState.daily);
                    slot.innerHTML = '<button class="coin-bonus-btn" onclick="collectAdcoin()">📺 দেখুন</button>';
                } else {
                    s.innerHTML = '🎉 আজকের ' + bnNum(adcoinState.daily) + ' বার শেষ! <b>১২ ঘণ্টা পর আবার বিজ্ঞাপন দেখে কয়েন কালেক্ট করতে পারবেন</b>';
                    /* 🆕 ১৬শ রাউন্ড: লাইভ কাউন্টডাউন (HH:MM:SS) — মালিকের নির্দেশ: "একটা টাইমিং দিয়ে দিবা
                       যে ১২ ঘন্টা পর এটা আবারও চালু হবে" — দৈনিক-বোনাসের টাইমারের মতোই চলবে */
                    slot.innerHTML = '<span class="coin-cd-chip" id="adcoinCdChip">⏳ --:--:--</span>';
                    startAdcoinCdTick();
                }
            }
            let adcoinCdTimer = null;
            function startAdcoinCdTick() {
                if (adcoinCdTimer) clearInterval(adcoinCdTimer); adcoinCdTimer = null;
                if (!adcoinState || !adcoinState.cd_until_ms) return;
                const _tick = function() {
                    const el = document.getElementById('adcoinCdChip');
                    const left = Math.max(0, Math.floor((adcoinState.cd_until_ms - Date.now()) / 1000));
                    if (!el) { if (!left) { if (adcoinCdTimer) clearInterval(adcoinCdTimer); adcoinCdTimer = null; } return; }
                    const hh = Math.floor(left / 3600), mm = Math.floor((left % 3600) / 60), ss = left % 60;
                    el.innerText = '⏳ ' + bnNum(hh) + ':' + (mm < 10 ? '০' : '') + bnNum(mm) + ':' + (ss < 10 ? '০' : '') + bnNum(ss);
                    if (left <= 0) { if (adcoinCdTimer) clearInterval(adcoinCdTimer); adcoinCdTimer = null; loadAdcoin(); }
                };
                _tick(); adcoinCdTimer = setInterval(_tick, 1000);
            }
            /* 💰 কয়েন-কালেক্ট UI — 🆕 ২১শ রাউন্ড (মালিকের স্ক্রিনশট-১/২ হুকুম হুবহু):
               অ্যাড দেখা শেষ হতেই **সাথে সাথে** বড় পপআপ: "🎉 আপনার অ্যাড দেখা সফল হয়েছে!
               আপনি +৫ কয়েন পেয়েছেন" — কয়েন ব্যালেন্সও এই মুহূর্তেই আপডেট (ইনস্ট্যান্ট)।
               পপআপ ~৩ সেকেন্ড থেকে নিজে বন্ধ হলে — আর বাকি থাকলে সাথে সাথেই পরের অ্যাডের
               বাটন (২ নম্বর → ৩ নম্বর); ৩টা শেষ হলে ১২ ঘণ্টার চলমান কুলডাউন-টাইমার। */
            function adcoinCollectedUI(d) {
                closeModal('adModal'); resetAdModal();
                if (typeof coinState !== 'undefined' && typeof d.coins === 'number') coinState.coins = d.coins;
                const hb = document.getElementById('hdrCoinBal'); if (hb) hb.innerText = d.coins || 0;
                if (adcoinState) { adcoinState.n = d.n; adcoinState.daily = d.daily; adcoinState.can = !!d.can; adcoinState.cooldown_h = d.cooldown_h || 0; adcoinState.cd_until_ms = d.cd_until_ms || null; }
                renderAdcoinRow();  // ← ব্যালেন্স + প্রগ্রেস এই মুহূর্তেই বসে (অপেক্ষা নেই)
                const _cdTxt = d.can ? '' : '<br>এখন <b>১২ ঘণ্টার কুলডাউন</b> চলবে — পরে আবার বিজ্ঞাপন দেখে কয়েন কালেক্ট করতে পারবেন!';
                showAdDonePopup('📺 আপনার অ্যাড দেখা <b>সফল</b> হয়েছে!<br>আপনি <b>+' + bnNum(d.reward) + ' কয়েন</b> পেয়েছেন (' + bnNum(d.n) + '/' + bnNum(d.daily) + ')।' + _cdTxt,
                    function() {  /* পপআপ বন্ধ হলেই নিচের ধাপ */
                        if (d.can) {
                            /* মালিকের নিয়ম: +৫ এর সাথে সাথেই পরের অ্যাড (২ নম্বর, ৩ নম্বর) */
                            activeFileId = ''; activeIsAdult = false;
                            adGatePurpose = 'adcoin';
                            resetAdModal();
                            const _st = document.getElementById('adStepText');
                            if (_st) _st.innerHTML = '✅ <b>+' + bnNum(d.reward) + ' কয়েন</b> যোগ হয়েছে (আজ ' + bnNum(d.n) + '/' + bnNum(d.daily) + ')! এবার <b>অ্যাড কাউন্ট ' + bnNum(d.n + 1) + '</b> — নিচের বাটনে ক্লিক করে পরের বিজ্ঞাপন দেখুন।';
                            const _ob = document.getElementById('adClickBtn');
                            _ob.innerText = '📺 বিজ্ঞাপন ' + bnNum(d.n + 1) + '/' + bnNum(d.daily) + ' খুলুন';
                            document.getElementById('adModal').style.display = 'flex';
                        } else {
                            loadAdcoin();  /* ৩টা শেষ → ১২ ঘণ্টার কুলডাউন-টাইমার চলবে */
                        }
                    });
            }
            async function collectAdcoin() {
                if (!adcoinState || !adcoinState.can) return;
                /* 🆕 ১৫শ রাউন্ড: হুবহু আগের (রিপো) ফ্লো — চাপলেই গেট; আগে-ফিরলে টোস্ট */
                /* 🆕 ১৭শ রাউন্ড: old-adModal ফ্লো হুবহু — মোডাল খুললেই "বিজ্ঞাপন খুলুন" বাটন
                   (কোনো লোডিং নেই) → অ্যাড → ফিরতেই ভেরিফাই → কয়েন (autoSendAfterAd-এর 'adcoin' শাখা) */
                activeFileId = ''; activeIsAdult = false;
                adGatePurpose = 'adcoin';
                resetAdModal();
                document.getElementById('adModal').style.display = 'flex';
            }
            setTimeout(function() { loadMonetag(); }, 500);  // 📺 পেজ লোডেই মনিটেক-কনফিগ + SDK

            function handleFileClick(fileId, isFree, isAdult) {
                activeFileId = fileId; activeIsAdult = isAdult;
                // 🔓 মালিকের ১০ম রাউন্ড: VIP বা আনলকড হলে সরাসরি ডেলিভারি (সার্ভারও unlocked_movies দেখে গেট-ফ্রি);
                // 🆕 ১৭শ রাউন্ড (মালিকের হুকুম): লকড কোয়ালিতিতে ক্লিক → **আনলক-মেনু** (old-রিপো সেম-টু-সেম):
                //    📺 বিজ্ঞাপন দেখে আনলক (Monetag) / 🔗 বিজ্ঞাপন দেখে আনলক (১০ সেকেন্ড) /
                //    👥 বন্ধুকে পোস্টার শেয়ার করে আনলক / 🪙 ৩০ কয়েন দিয়ে আনলক
                if (isUserVip || unlockState.unlocked || isFree) { sendFileRequest(fileId); return; }
                let _f = null; try { _f = (seriesState.files || []).find(function(f) { return f.id === fileId; }); } catch(e) {}
                let _t = ''; try { _t = detailTitle(activeDetailMovie); } catch(e) {}
                openQUnlock(fileId, (_f && _f.quality) || 'HD', _t, isAdult);
            }
            
            // 💰 অ্যাড রাউন্ড সিস্টেম: ad_count সেটিং অনুযায়ী ১টির বেশি অ্যাড দেখানো যায় + লিংক রোটেশন (Adsterra ↔ Monetag)
            function resetAdModal() {
                adStartTime = 0; adRound = 0; adAwayMs = 0; adAwayStart = null; adWasHidden = false; gateOpening = false; adAutoTriggered = false; adMonetagFlow = false; adSkipMonetagRoll = false;  /* 🛠 মনিটেক-ফ্ল্যাগও রিসেট — পুরনো ফ্লো পরের গেটে ভুল চালু হবে না */
                clearGateLS();  // 🔧 রিকভারি-রেকর্ডও বাতিল
                // 🛡️ চলমান সার্ভার-গেট বাতিল (TRY AGAIN / BACK চাপলে পুরনো গেট আর গোনা হবে না)
                if (currentGateId) { try { fetch('/api/ad/abort', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({gateId: currentGateId, initData: INIT_DATA}), keepalive: true}).catch(function(){}); } catch(e) {} currentGateId = null; }
                if (adCountdownTimer) { clearInterval(adCountdownTimer); adCountdownTimer = null; }
                let stepEl = document.getElementById('adStepText');
                let warn = ' ⚠️ সময়ের আগে ফিরে এলে আবার শুরু থেকে দেখতে হবে!';
                /* 🆕 ১৭শ রাউন্ড: purpose-'file' ছাড়া (আনলক-কাউন্ট/কয়েন) প্রতি মোডাল = এক অ্যাড —
                   old-সেম টেক্সট; 'file'-মোডে রাউন্ড-টেক্সট আগের মতোই */
                if (adGatePurpose !== 'file') { stepEl.innerHTML = `লিংকে ক্লিক করে বিজ্ঞাপনটি দেখুন এবং কমপক্ষে <b>${adSettings.ad_wait} সেকেন্ড</b> অ্যাড পেজে থাকুন — সময় শেষে অ্যাপে ফিরে এলেই অটোমেটিক প্রদান হবে!${warn}`; }
                else if(adSettings.ad_count > 1) { stepEl.innerHTML = `আপনাকে মোট <b>${adSettings.ad_count}টি</b> বিজ্ঞাপন দেখতে হবে। প্রতিটি লিঙ্কে ক্লিক করে কমপক্ষে <b>${adSettings.ad_wait} সেকেন্ড</b> অ্যাড পেজে থাকুন — সময় শেষে অ্যাপে ফিরে এলেই ফাইলটি অটোমেটিক পাঠানো হবে!${warn}`; }
                else { stepEl.innerHTML = `লিংকে ক্লিক করে বিজ্ঞাপনটি দেখুন এবং কমপক্ষে <b>${adSettings.ad_wait} সেকেন্ড</b> অ্যাড পেজে থাকুন — সময় শেষে অ্যাপে ফিরে এলেই ফাইলটি অটোমেটিক পাঠানো হবে!${warn}`; }
                document.getElementById('adClickBtn').innerText = 'বিজ্ঞাপন খুলুন';
                document.getElementById('adClickBtn').style.display = 'block';
            }
            /* 🆕 ১৭শ রাউন্ড: গেট-মোডালের "ব্যাক" — ফাইল-মোডে old-সেম ডাউনলোড লিস্টে; কাউন্ট/কয়েন-মোডে
               স্টেট-ফিরত (busy রিলিজ) — ইউজার কোথাও আটকে থাকবে না */
            function adGateBackUI() {
                closeModal('adModal'); resetAdModal();
                if (adGatePurpose !== 'file') {
                    if (typeof unlockState !== 'undefined') { unlockState.busy = false; renderUnlockZone(); }
                    adGatePurpose = 'file';
                }
                /* 🛠 ডাউনলোড-লিস্ট এখন মুভি-পেজেই — ব্যাক = শুধু মোডাল বন্ধ */
            }
            
            // 🎲 র‍্যান্ডম লিংক পিক: প্রতিবার ক্লিকে পুল থেকে র‍্যান্ডম লিংক সিলেক্ট হয় —
            // শুধু সেইম লিংক পরপর দুইবার যাবে না (এই সেশনে সর্বশেষ যেটা খোলা হয়েছে সেটা বাদ দিয়ে)
            let lastOpenedNormal = ''; let lastOpenedAdult = '';
            function pickRandomLink(isAdult) {
                let pool = (isAdult && ADULT_DIRECT_LINKS && ADULT_DIRECT_LINKS.length > 0) ? ADULT_DIRECT_LINKS : (DIRECT_LINKS && DIRECT_LINKS.length > 0 ? DIRECT_LINKS : null);
                if (!pool) return null;
                let last = isAdult ? lastOpenedAdult : lastOpenedNormal;
                let candidates = pool.filter(function(u) { return u !== last; });
                if (candidates.length === 0) candidates = pool;
                let link = candidates[Math.floor(Math.random() * candidates.length)];
                if (isAdult) lastOpenedAdult = link; else lastOpenedNormal = link;
                return link;
            }
            
            // 🔥 স্পন্সর অ্যাড কার্ড — ডাউনলোড বাটনের মত সাইজ, এনগেজমেন্ট ক্যাপশন ("সারপ্রাইজ") যাতে মানুষ ক্লিক করতে চায়;
            // ক্লিক করলে র‍্যান্ডম ডাইরেক্ট লিংক খোলে (হোম ফিড + ডাউনলোড পপ-আপ)
            function sponsorCardHTML(isAdult) {
                let link = pickRandomLink(isAdult);
                if (!link) return '';
                return `<div class="sponsor-card" onclick="event.stopPropagation(); tg.openLink('${link}')">
                    <div class="sponsor-emoji">🎁</div>
                    <div class="sponsor-txt">
                        <div class="sponsor-title">আপনার জন্য সারপ্রাইজ অপেক্ষা করছে!</div>
                        <div class="sponsor-sub">ভিতরে কী আছে দেখতে ক্লিক করুন 👀</div>
                    </div>
                    <span class="sponsor-tag">🔥 Sponsored</span>
                </div>`;
            }
            
            // 🛡️ অ্যান্টি-বাইপাস হেল্পার: শুধু অ্যাড পেজে (মিনি অ্যাপ লুকানো থাকা অবস্থায়) কাটানো সময়ই গোনা হয়;
            // অ্যাপে ফিরে বসে থাকলে টাইমার এগোবে না — আগে ফিরলে আবার শুরু থেকে অ্যাড দেখতে হবে
            function adTotalAway() { return adAwayMs + (adAwayStart !== null ? (Date.now() - adAwayStart) : 0); }
            function adRemainSec() { return Math.max(0, Math.ceil((adSettings.ad_wait * 1000 - adTotalAway()) / 1000)); }

            // 📡 সার্ভার-বিকন: মিনি অ্যাপ লুকালে/ফোকাস হারালে (অ্যাড খুলল) 'away', ফিরলে 'back' — সার্ভার আসল অ্যাড-দেখার
            // সময় নিজে জমা রাখে। কনসোল থেকে টাইমার বদলালেও সার্ভারের হিসাব বদলায় না (PC বাইপাস বন্ধ)।
            function sendGateBeat(phase) {
                const gid = currentGateId || gateGateId;  // adModal আর ডিপ-লিংক গেট — দুটোতেই বিকন কাজ করবে
                if (!gid) return;
                try {
                    const blob = new Blob([JSON.stringify({gateId: gid, initData: INIT_DATA, phase: phase})], {type: 'application/json'});
                    if (navigator.sendBeacon && navigator.sendBeacon('/api/ad/beat', blob)) return;
                } catch(e) {}
                try { fetch('/api/ad/beat', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({gateId: gid, initData: INIT_DATA, phase: phase}), keepalive: true}).catch(function(){}); } catch(e) {}
            }

            // 🔧 রিলোড-রিকভারি (ফাইল-না-দেওয়ার বাগ ফিক্স): মোবাইলে অ্যাড থেকে ফিরলে কখনো কখনো মিনি-অ্যাপ
            // রিলোড হয়ে যায় — তখন চলমান গেটের gate_id JS-স্টেটের সাথে মুছে যেত → ইউজার ১০ সেকেন্ড
            // পুরো অ্যাড দেখে ফিরেও ফাইল পেত না। এখন gate_id localStorage-এ সেভ হয় — পেজ লোডে
            // সার্ভারকে জিজ্ঞেস করে: ওই গেটের সময় পুরো হয়ে থাকলে অটো-ভেরিফাই করে ফাইল ডেলিভারি!
            function saveGateLS(gid, fid, purpose) { try { localStorage.setItem('mb_pending_gate', JSON.stringify({g: gid, f: fid, p: purpose || '', t: Date.now()})); } catch(e) {} }
            function clearGateLS() { try { localStorage.removeItem('mb_pending_gate'); } catch(e) {} }
            async function recoverPendingGate() {
                let rec = null; try { rec = JSON.parse(localStorage.getItem('mb_pending_gate') || 'null'); } catch(e) {}
                if (!rec || !rec.g) return;
                // 🔧 বাগ-ফিক্স: আগে যাচাইয়ের আগেই রেকর্ড মুছে ফেলত — নেটওয়ার্ক একটু নাড়লেই ১০ সেকেন্ডের অ্যাড মানা গেট হারিয়ে যেত।
                // এখন: ৩০ মিনিট পুরনো হলে বাদ, নাহলে যাচাই সফল/চূড়ান্ত-ব্যর্থ হলেই রেকর্ড মোছা হবে — নেটওয়ার্ক-ফেল হলে রেকর্ড থেকে যায়,
                // পরের পেজ-লোডে আবার চেষ্টা হয় → অ্যাড দেখা ইউজার কখনোই ফাইল হারাবে না (bug 1 চূড়ান্ত ফিক্স)
                if (Date.now() - (rec.t || 0) > 30*60*1000) { clearGateLS(); return; }
                try {
                    const v = await _fetchJsonRetry('/api/ad/verify', {gateId: rec.g, initData: INIT_DATA}, 3);
                    if (v && v.ok && v.done) {
                        if (rec.p === 'watch') {
                            // 🛠 ফিক্স: Watch Now গেট ফাইল-ডেলিভারির গেট নয় — রিলোড-রিকভারিতে আর
                            //    ভুল "অ্যাড ভেরিফিকেশন পাওয়া যায়নি" এলার্ট/সতর্কতা-মোডালে ফেলে রাখা হবে না
                            clearGateLS();
                        } else if (rec.p === 'file_q' && rec.f) {
                            // 🛠 ফিক্স: কোয়ালিটি-আনলক রিলোড-রিকভারিতেও আগে আনলক-সেভ (তালা খোলা) → তারপর ফাইল
                            clearGateLS();
                            try { await _fetchJsonRetry('/api/web/unlock/file/ad', {movie_id: rec.f, kind: 'direct', gate_id: rec.g, initData: INIT_DATA}, 3); } catch(e2) {}
                            sendFileRequest(rec.f, true);
                        } else if (rec.f) {
                            clearGateLS();
                            sendFileRequest(rec.f, true);  // ✅ আগের অ্যাড পুরো দেখা ছিল → ফাইল অটো-ডেলিভারি
                        } else { clearGateLS(); }
                    }
                    else if (v && v.ok === false && v.msg && v.msg !== 'error') { clearGateLS(); }  // গেট আর নেই (বাতিল/খরচ) → রেকর্ড বাদ
                } catch(e) {}  // নেটওয়ার্ক সমস্যা → রেকর্ড রেখে দাও, পরে আবার হবে
            }

            /* 🆕 ১৩শ রাউন্ড: রিলোড-রিকভারি — অ্যাড খোলার সময় মিনি-অ্যাপ রিলোড হয়ে গেলেও (সব JS-স্টেট
               হারিয়ে) পেজ লোডেই সার্ভার-ভেরিফাই → পাস করলে ফ্লো-অনুযায়ী রেজাল্ট অটো-ডেলিভারি:
               কয়েন → +৫ কয়েন, কোয়ালিটি-আনলক → ফাইল, সব-আনলক → কাউন্ট/আনলক, ডাউনলোড → ফাইল */
            async function recoverAdGatePend() {
                let rec = null; try { rec = JSON.parse(localStorage.getItem('mb_adgate_pend') || 'null'); } catch(e) {}
                if (!rec || !rec.g) return;
                if (Date.now() - (rec.t || 0) > 30 * 60 * 1000) { try { localStorage.removeItem('mb_adgate_pend'); } catch(e2) {} return; }
                try {
                    const res = await fetch('/api/ad/verify', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({gateId: rec.g, initData: INIT_DATA})});
                    const v = await res.json();
                    if (v && v.ok && v.done) {
                        try { localStorage.removeItem('mb_adgate_pend'); } catch(e3) {}
                        showPulldown('✅ বিজ্ঞাপন যাচাই সফল — রেজাল্ট এক মুহূর্তে...', 'ok');
                        if (rec.f === 'adcoin') {
                            /* 🔧 ফিক্স: আগে ভুল endpoint '/api/web/ads/coin' কল হচ্ছিল (সার্ভারে এমন রুটই নেই — ৪০৪
                               খেয়ে কয়েন যোগ হত না)। আসল রুট '/api/web/coins/adcollect' — রিলোড-রিকভারিতেও
                               এখন হুবহু autoSendAfterAd-এর 'adcoin' শাখার মতোই কয়েন যোগ হবে। */
                            const r2 = await fetch('/api/web/coins/adcollect', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({kind: 'direct', gate_id: rec.g, initData: INIT_DATA})});
                            const d2 = await r2.json();
                            if (d2 && d2.ok) {
                                /* 🆕 ২১শ রাউন্ড: হুবহু মেইন-ফ্লোর মতো — সাকসেস-পপআপ + পরের অ্যাড */
                                adcoinCollectedUI(d2);
                            } else showPulldown('⚠️ কয়েন যোগ হয়নি — ' + ((d2 && d2.msg === 'wait') ? 'কুলডাউন চলছে, পরে চেষ্টা করুন' : 'আবার চেষ্টা করুন'), 'info');
                        } else if (rec.f === 'file_unlock' && rec.m) {
                            const r2 = await fetch('/api/web/unlock/file/ad', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({movie_id: rec.m, kind: 'direct', gate_id: rec.g, initData: INIT_DATA})});
                            const d2 = await r2.json();
                            if (d2 && d2.ok) {
                                /* 🆕 ১৪শ রাউন্ড (স্ক্রিনশট-৫): আনলকের সাথে সাথে **তালা খুলে যাবে** — ফাইল
                                   অটো-পাঠানো বাদ; ইউজার কোয়ালিটিতে ক্লিক করলেই ফাইল চলে আসবে */
                                showPulldown('🎉 কোয়ালিটি আনলক হয়ে গেছে — এখন কোয়ালিটিতে ক্লিক করলেই ফাইল চলে আসবে!', 'ok');
                                try { renderSeriesPage(seriesState.page || 1); } catch(e3) {}
                                try { loadUnlockState(activeDetailMovie); } catch(e4) {}
                            } else showPulldown('⚠️ আনলক হয়নি — আবার চেষ্টা করুন', 'info');
                        } else if (rec.f === 'unlock_all' && rec.m) {
                            /* 🆕 ২১শ রাউন্ড: কাউন্ট এখন অ্যাড দেখা শেষ হলেই বসে — রিলোড-রিকভারিতেও
                               ভেরিফাইড গেটসহ কাউন্ট বসবে (গেট flow='unlock_all', ডাবল-কাউন্ট নেই:
                               এক গেট = এক কাউন্ট, গেট ভেরিফাইড হয়েছেই কেবল এখানে আসা) */
                            await unlockAllCount(rec.m, rec.g);
                        } else if (rec.f === 'download' && rec.m) {
                            sendFileRequest(rec.m, true);
                        }
                    } else if (v && v.ok && typeof v.remain === 'number') {
                        /* এখনো সময় বাকি → সতর্কতা; রেকর্ড মুছে দাও (ইউজার আবার দেখবে) */
                        try { localStorage.removeItem('mb_adgate_pend'); } catch(e3) {}
                        showPulldown('⏰ বিজ্ঞাপন পুরো দেখা হয়নি — আর ' + bnNum(v.remain) + ' সেকেন্ড বাকি ছিল। আবার বিজ্ঞাপন দেখুন!', 'info');
                    } else { try { localStorage.removeItem('mb_adgate_pend'); } catch(e3) {} }
                } catch(e) {}  // নেটওয়ার্ক-ফেল → রেকর্ড রেখে দাও, পরের লোডে আবার
            }
            async function openAdLink() {
                if (gateOpening) return; gateOpening = true;
                document.getElementById('adClickBtn').style.display = 'none';
                /* 🆕 মনিটেক-ফ্লো (ডাইরেক্ট-লিঙ্কের সেম সিস্টেম): সতর্কতা-মোডালের "📺 বিজ্ঞাপন দেখুন"
                   ক্লিক → মিনি-অ্যাপের ভিতরেই মনিটেক-অ্যাড → শেষ হলে সাথে সাথে আনলক + ফাইল।
                   মনিটেক না চললে সাধারণ "বিজ্ঞাপন খুলুন" মোডে ফিরিয়ে দেওয়া হয় — আটকায় না। */
                const _mixMt = (adGatePurpose === 'adcoin' || adGatePurpose === 'unlock_count') &&
                               !activeIsAdult && !adSkipMonetagRoll && monetagState.enabled &&
                               (((monetagState.codes || []).length || (monetagState.links || []).length) > 0);
                if (adMonetagFlow || (_mixMt && Math.random() < 0.5)) {
                    adMonetagFlow = false;
                    const _mflow = (adGatePurpose === 'adcoin') ? 'adcoin' : ((adGatePurpose === 'unlock_count') ? 'unlock_all' : 'file_unlock');
                    let how = null;
                    try { how = await runMonetagRewarded(_mflow, activeFileId, activeIsAdult); } catch(eM) { how = null; }
                    if (how && (how.how === 'code' || how.how === 'direct')) {
                        gateOpening = false;
                        closeModal('adModal');
                        const _kind = (how.how === 'direct') ? 'direct' : 'monetag';
                        if (adGatePurpose === 'adcoin') {
                            /* 💰 কয়েন: অ্যাড শেষ হতেই সাথে সাথে +৫ — কোনো অপেক্ষা নেই */
                            try {
                                const d = await _fetchJsonRetry('/api/web/coins/adcollect', {initData: INIT_DATA, kind: _kind, gate_id: (how.gate_id || '')}, 4);
                                if (d && d.ok) { adcoinCollectedUI(d); return; }
                                closeModal('adModal'); resetAdModal();
                                if (d && d.msg === 'cooldown') showToast('⏳ আজকের ' + bnNum(d.daily) + ' বার শেষ — ১২ ঘণ্টা পর আবার বিজ্ঞাপন দেখুন!', false);
                                else showToast('⚠️ কালেক্ট করা যায়নি — আবার চেষ্টা করুন', false);
                                loadAdcoin(); return;
                            } catch(e2) { closeModal('adModal'); resetAdModal(); showToast('⚠️ নেটওয়ার্ক সমস্যা', false); return; }
                        }
                        if (adGatePurpose === 'unlock_count') {
                            /* 🆕 ২১শ রাউন্ড: মনিটেক-অ্যাড পুরো চলেছে → এখনই কাউন্ট বসবে + পপআপ
                               ("সফলভাবে N নম্বর কমপ্লিট — এখন N+১ কমপ্লিট করুন")। মনিটেক-লিঙ্ক-ফলব্যাকে
                               ভেরিফাইড গেট পাওয়া গেলে সেটাও সার্ভারে যাচাই হবে (কঠোর প্রহরী)। */
                            adGatePurpose = 'file';
                            await unlockAllCount(activeFileId, (how.gate_id || ''));
                            return;
                        }
                        /* প্রতি-কোয়ালিটি আনলক (file_q): অ্যাড শেষ = আনলক + ফাইল সাথে সাথে */
                        try {
                            const d = await _fetchJsonRetry('/api/web/unlock/file/ad', {movie_id: activeFileId, kind: _kind, gate_id: (how.gate_id || ''), initData: INIT_DATA}, 4);
                            if (d && d.ok) {
                                markFilesUnlocked([activeFileId]);
                                if (activeQFile) qMarkUnlocked('✅ আপনি সফলভাবে কোয়ালিটি আনলক করেছেন — ফাইল পাঠানো হচ্ছে!');
                                sendFileRequest(activeFileId, true);
                                return;
                            }
                        } catch(e2) {}
                        sendFileRequest(activeFileId, true);  // সেভ ফেল হলেও গেট/আনলক সার্ভারে থাকলে ফাইল যাবে
                        return;
                    }
                    /* 🆕 ২২শ রাউন্ড (মালিকের হুকুম — "মনিটেক কাজ করতেছে না"): আগে মোডাল রিসেট হয়ে
                       আরেক ক্লিকে ফিরত, আর সেই ক্লিকেও আবার মনিটেক-রোল পড়ত → ইউজার মনিটেক-লুপে
                       আটকাত, অ্যাড দেখার পরও সতর্কতা-পেজে ফিরে যেত। এখন এই ক্লিকেই সাধারণ
                       ডাইরেক্ট-লিঙ্ক গেট চালু হবে — কেউ খালি-হাতে ফিরবে না, কোনো লুপ নেই। */
                    adSkipMonetagRoll = true;
                    try { document.getElementById('adStepText').innerHTML = 'লিঙ্কে ক্লিক করে বিজ্ঞাপনটি দেখুন এবং কমপক্ষে <b>' + bnNum(adSettings.ad_wait) + ' সেকেন্ড</b> অ্যাড পেজে থাকুন — সময় শেষে অ্যাপে ফিরে এলেই অটোমেটিক প্রদান হবে!⚠️ সময়ের আগে ফিরে এলে আবার শুরু থেকে দেখতে হবে!'; } catch(eTxt) {}
                }
                try {
                    // 🛡️ লিংক + gate_id সার্ভার থেকেই আসে (র‍্যান্ডম, no-repeat) — ক্লায়েন্টে লিংক বদলানোর সুযোগ নেই
                    /* 🆕 ১৮শ রাউন্ড (মালিকের "অ্যাডস দেখা শেষে ফেল মারছে" ফিক্স): গেট-ফ্লো purpose অনুযায়ী —
                       কাউন্ট-অ্যাড = 'unlock_all', কয়েন-অ্যাড = 'adcoin', ফাইল-আনলক = 'file_unlock' —
                       সার্ভার unlock/ad / coins/adcollect যাচাই-এ এই flow-ই খোঁজে; ভুল flow গেলেই
                       "⚠️ অ্যাড-কাউন্টে হয়নি / কালেক্ট করা যায়নি" ফেল আসত */
                    const _gflow = (adGatePurpose === 'unlock_count') ? 'unlock_all' : ((adGatePurpose === 'adcoin') ? 'adcoin' : 'file_unlock');
                    const res = await fetch('/api/ad/start', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({initData: INIT_DATA, movieId: String(activeFileId || ''), adult: !!activeIsAdult, flow: _gflow})});
                    const g = await res.json();
                    if (!g.ok || !g.link) {
                        // লিংক পুল খালি/সমস্যা → ইউজার যেন আটকে না থাকে
                        gateOpening = false; finishAdRounds(); return;
                    }
                    currentGateId = g.gate_id; lastGateLink = g.link;
                    saveGateLS(g.gate_id, String(activeFileId || ''), adGatePurpose);  // 🔧 রিলোড-রিকভারি: gate_id + purpose সেভ
                    if (g.wait) adSettings.ad_wait = g.wait;
                    if (g.count) adSettings.ad_count = Math.max(1, g.count);
                    tg.openLink(g.link);
                    adStartTime = Date.now(); adAutoTriggered = false;
                    // 🛡️ অ্যাড খুলল — থাকার সময় visibility/blur বিকনে সার্ভারে জমা হবে;
                    //    বাটনের কাউন্টডাউন এখন ওয়াল-ক্লক — PC-তে এক্সটার্নাল ব্রাউজারে অ্যাড খুললেও আর আটকে থাকবে না
                    adAwayMs = 0; adAwayStart = null; adWasHidden = false;
                    if (adCountdownTimer) clearInterval(adCountdownTimer);
                    // 📡 মালিকের নতুন অটো-সেন্ড ফ্লো: কাউন্টডাউনের কোনো বাটন আর নেই। ১০ সেকেন্ড পূর্ণ +
                    // ইউজার অ্যাড থেকে অ্যাপে ফিরে এলে (hidden→visible) সাথে সাথে "Sending File..." + ফাইল ডেলিভারি।
                    // (adWasHidden = ইউজার সত্যিই অ্যাড পেজে গিয়েছিল; adAwayStart = null = এখন ফিরে এসেছে —
                    //  এগুলোই অ্যান্টি-বাইপাস সিস্টেমের আস্থার সিগন্যাল, সেগুলোকেই অটো-ট্রিগারে বিশ্বাস করা হচ্ছে)
                    adCountdownTimer = setInterval(() => {
                        const remain = Math.max(0, Math.ceil((adSettings.ad_wait * 1000 - (Date.now() - adStartTime)) / 1000));
                        if (remain <= 0 && adWasHidden && adAwayStart === null) {
                            clearInterval(adCountdownTimer); adCountdownTimer = null;
                            autoSendAfterAd();
                        }
                    }, 250);
                } catch(e) {
                    gateOpening = false;
                    document.getElementById('adClickBtn').style.display = 'block';
                }
            }

            /* 🛠 নেটওয়ার্ক-রিট্রাই হেল্পার (মালিকের স্ক্রিনশট-১/৩ ফিক্স): অ্যাড থেকে ফিরে এলে অনেক মোবাইলে
               ৪জি/নেটওয়ার্ক একটু নাড়লেই fetch ফেল করত → ইউজার "নেটওয়ার্ক সমস্যা" পপআপ খেত।
               এখন প্রতিটা অটো-স্টেপে ৪ বার পর্যন্ত চুপচাপ রিট্রাই (১.২ সেকেন্ড ফাঁক) — ইউজার কিছুই দেখে না,
               অ্যাড দেখা শেষ করলেই ফাইল/আনলক/কয়েন নিশ্চিত হাতে পাবে। */
            async function _fetchJsonRetry(url, body, tries) {
                tries = tries || 4;
                let lastErr = null;
                for (let i = 0; i < tries; i++) {
                    try {
                        const res = await fetch(url, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
                        return await res.json();
                    } catch(e) { lastErr = e; }
                    if (i < tries - 1) await new Promise(function(r) { setTimeout(r, 1200); });
                }
                throw (lastErr || new Error('network'));
            }

            // 📡 মালিকের নতুন অটো-সেন্ড ফ্লো: ১০ সেকেন্ড শেষ হয়ে অ্যাপে ফিরতেই — কোনো বাটন চাপা লাগবে না।
            // সাথে সাথে "Sending File..." দেখিয়ে সার্ভার-ভেরিফাই → সব রাউন্ড শেষ হলে ফাইল ডেলিভারি
            // (sendFileRequest নিজেই অটো-রিডাইরেক্ট + মিনি অ্যাপ ক্লোজ করে); আরও রাউন্ড বাকি থাকলে পরের অ্যাড খুলতে বলা হবে।
            async function autoSendAfterAd() {
                if (adAutoTriggered || adStartTime === 0 || !currentGateId) return;
                adAutoTriggered = true;
                /* 🛠 ফিক্স: 'file' আর 'file_q' — দুই মোডেই ফিরতেই "Sending File..." স্ক্রিন
                   (file_q-তেও অ্যাড শেষ হতেই আনলক + ফাইল দুটোই সাথে সাথে — কোনো এক্সট্রা ক্লিক নেই) */
                if (adGatePurpose === 'file' || adGatePurpose === 'file_q') showSending();
                try {
                    // 🛡️ সার্ভার-ভেরিফাই: আসল সময় সার্ভারের হিসাব — ক্লায়েন্ট শুধু ফল দেখায়
                    // 🛠 নেটওয়ার্ক-রিট্রাই: ৪ বার পর্যন্ত চুপচাপ চেষ্টা — "নেটওয়ার্ক সমস্যা" পপআপ আর আসবে না
                    const v = await _fetchJsonRetry('/api/ad/verify', {gateId: currentGateId, initData: INIT_DATA}, 4);
                    if (v.ok && v.done) {
                        /* 🆕 ১৭শ রাউন্ড: purpose-ভেদে ফল — 'file' = old-রিপোর হুবহু ফাইল-ডেলিভারি;
                           'file_q' = প্রতি-কোয়ালিটি আনলক-সেভ + ফাইল; 'unlock_count' = অ্যাড-কাউন্ট; 'adcoin' = কয়েন */
                        const _gid = currentGateId; currentGateId = null; gateOpening = false;
                        adStartTime = 0; adAutoTriggered = false;
                        if (adCountdownTimer) { clearInterval(adCountdownTimer); adCountdownTimer = null; }
                        try { localStorage.removeItem('mb_adgate_pend'); } catch(eP) {}
                        if (adGatePurpose === 'file_q') {
                            /* 🛠 ফিক্স (মালিকের হুকুম): অ্যাড শেষ হতেই সতর্কতা-মোডাল বন্ধ → আনলক-সেভ + ফাইল
                               সাথে সাথে — কোনো এক্সট্রা ক্লিক/আটকে-থাকা নেই (old-রিপোর হুবহু ফ্লো) */
                            closeModal('adModal');
                            try {
                                const d = await _fetchJsonRetry('/api/web/unlock/file/ad', {movie_id: activeFileId, kind: 'direct', gate_id: _gid, initData: INIT_DATA}, 4);
                                if (d && d.ok) {
                                    markFilesUnlocked([activeFileId]);
                                    if (activeQFile) qMarkUnlocked('✅ আনলক হয়েছে — ফাইল অটোমেটিক পাঠানো হয়েছে!');
                                    sendFileRequest(activeFileId, true);  // 📡 old-ফ্লো: ফিরতেই অটো-ফাইল
                                } else {
                                    // সেভ ফেল হলেও ভেরিফাইড গেট সার্ভারে থাকে (১৫ মিনিট) → ফাইল যাবেই
                                    sendFileRequest(activeFileId, true);
                                }
                            } catch(e2) {
                                // 🛠 নেটওয়ার্ক পুরোপুরি ফেল → চুপচাপ ফাইল-সেন্ডে ফলব্যাক (গেট ভেরিফাইড — ফাইল যাবে)
                                try { sendFileRequest(activeFileId, true); } catch(e3) {}
                            }
                            adGatePurpose = 'file'; return;
                        }
                        if (adGatePurpose === 'unlock_count') {
                            hideSending();
                            /* 🆕 ২১শ রাউন্ড: ডাইরেক্ট-লিঙ্ক অ্যাড পুরো দেখে ফিরেছে + গেট ভেরিফাইড →
                               এখনই কাউন্ট বসবে (ভেরিফাইড gate_id-সহ) + পপআপ। কাউন্ট আর ক্লিকে
                               বাড়ে না — অ্যাড দেখা শেষ হওয়াই প্রমাণ। */
                            closeModal('adModal'); resetAdModal();
                            adGatePurpose = 'file';
                            await unlockAllCount(activeFileId, _gid);
                            return;
                        }
                        if (adGatePurpose === 'adcoin') {
                            /* 💰 ফিরতেই সাথে সাথে +৫ কয়েন + পরের অ্যাড (adcoinCollectedUI সব সামলায়) */
                            try {
                                const d = await _fetchJsonRetry('/api/web/coins/adcollect', {initData: INIT_DATA, kind: 'direct', gate_id: _gid}, 4);
                                if (d && d.ok) { adcoinCollectedUI(d); adGatePurpose = 'file'; return; }
                                closeModal('adModal'); resetAdModal();
                                if (d && d.msg === 'cooldown') showToast('⏳ আজকের ' + bnNum(d.daily) + ' বার শেষ — ১২ ঘণ্টা পর আবার বিজ্ঞাপন দেখুন!', false);
                                else showToast('⚠️ কালেক্ট করা যায়নি — আবার চেষ্টা করুন', false);
                                loadAdcoin();
                            } catch(e2) { closeModal('adModal'); resetAdModal(); showToast('⚠️ নেটওয়ার্ক সমস্যা', false); }
                            adGatePurpose = 'file'; return;
                        }
                        adRound++;
                        if (adRound >= adSettings.ad_count) {
                            finishAdRounds();  // → sendFileRequest: ফাইল ডেলিভারি + অটো-রিডাইরেক্ট + ক্লোজ
                        } else {
                            // পরের অ্যাড রাউন্ড — ব্রাউজার-নিয়মে অ্যাড-লিংক অটো-খোলা যায় না, ইউজার নিজে খুলবে
                            hideSending();
                            tg.showAlert(`✅ দারুণ! এবার পরের বিজ্ঞাপনটি দেখুন (${adRound + 1}/${adSettings.ad_count})`);
                            let oBtn = document.getElementById('adClickBtn');
                            oBtn.style.display = 'block';
                            oBtn.innerText = `বিজ্ঞাপন ${adRound + 1}/${adSettings.ad_count} খুলুন`;
                            adAutoTriggered = false;  // পরের রাউন্ডের অটো-সেন্ড আবার চালু
                        }
                    } else {
                        hideSending();
                        let remaining = (v && typeof v.remain === 'number') ? v.remain : 0;
                        if (v.ok === false) {
                            // auth/error/bad_gate — যাচাই-ই হয়নি, স্পষ্ট মেসেজ
                            resetAdModal();
                            tg.showAlert('⚠️ যাচাই করা গেল না — আবার অ্যাড খুলে চেষ্টা করুন।');
                        } else if (remaining > 0) {
                            // 🛡️ নেটওয়ার্ক-রেসে সামান্য সময় বাকি থাকলে সেই সামান্যটুকু পরে আবার অটো-চেষ্টা
                            // (সার্ভারে ১.২ সেকেন্ড গ্রেস আছে — সাধারণত এই শাখায় আসাই লাগে না)
                            setTimeout(function() { adAutoTriggered = false; autoSendAfterAd(); }, Math.min(remaining, 3) * 1000);
                        } else { resetAdModal(); }
                    }
                } catch(e) {
                    /* 🛠 ফিক্স (মালিকের স্ক্রিনশট-৩): "নেটওয়ার্ক সমস্যা" ভয়ংকর পপআপ আর নেই —
                       গেট সার্ভারে ভেরিফাইড থাকে (১৫ মিনিট), তাই চুপচাপ ৩ সেকেন্ড পরে আবার অটো-চেষ্টা হবে।
                       ইউজার অ্যাড পুরো দেখে ফিরে এসেছে — ফাইল/আনলক নিশ্চিত পাবে, কোথাও আটকাবে না। */
                    adAutoTriggered = false;
                    setTimeout(function() { autoSendAfterAd(); }, 3000);
                }
            }

            /* 🛠 মালিকের সমস্যার মূল-ফিক্স (২০শ রাউন্ড): অনেক মোবাইলে অ্যাড থেকে ফিরলে visibilitychange
               ইভেন্ট আসেই না — তাই ১০ সেকেন্ড পুরো দেখে ফিরেও "Sending File..."/কয়েন/আনলক অনেকক্ষণ
               পরে বা চাপ দিলে চালু হত। এখন visibility + focus + ট্যাপ (pointerdown/touchstart) — যেকোনো
               একটাতেই সময় পূর্ণ হয়ে থাকলে সাথে সাথে অটো-ফ্লো চালু (ফাইল/কয়েন/আনলক — সার্ভার যাচাইসহ)। */
            function adReturnTrigger() {
                if (adAutoTriggered || adStartTime === 0 || !currentGateId) return;
                if (document.hidden) return;
                const remain = Math.max(0, Math.ceil((adSettings.ad_wait * 1000 - (Date.now() - adStartTime)) / 1000));
                if (remain <= 0) {
                    /* 🆕 ২১শ রাউন্ড (স্ক্রিনশট-৫-এর ভুয়া "আগে ফিরেছেন" মেসেজের অর্ধেক ফিক্স):
                       আগে এখানে adAwayStart = null সেট হত — কিন্তু অ্যাড-পেজে কাটানো সময় adAwayMs-এ
                       যোগ হত না → ঠিক এরপরই চলা adUserReturned() ভুল করে "সময় বাকি" হিসাব করত।
                       এখন সময়টা আগে adAwayMs-এ যোগ করে তারপর রিসেট — হিসাব আর ভুল হবে না। */
                    if (adAwayStart !== null) { adAwayMs += Date.now() - adAwayStart; }
                    adWasHidden = true; adAwayStart = null;
                    if (adCountdownTimer) { clearInterval(adCountdownTimer); adCountdownTimer = null; }
                    try { autoSendAfterAd(); } catch(e) {}
                }
            }
            document.addEventListener('visibilitychange', function() { if (document.visibilityState === 'visible') adReturnTrigger(); });
            window.addEventListener('focus', adReturnTrigger);
            window.addEventListener('pointerdown', adReturnTrigger);
            window.addEventListener('touchstart', adReturnTrigger, {passive: true});

            function finishAdRounds() {
                adStartTime = 0; adAwayMs = 0; adAwayStart = null; gateOpening = false;
                clearGateLS();  // 🔧 গেট শেষ — রিকভারি-রেকর্ড মুছে দাও (ডুপ্লিকেট যোগাযোগ বন্ধ)
                if (adCountdownTimer) { clearInterval(adCountdownTimer); adCountdownTimer = null; }
                closeModal('adModal');
                // 📳 ফাইল ডেলিভারির সময় কোনো ভাইব্রেট নেই (মালিকের চূড়ান্ত নির্দেশ) — ঝাঁকুনি শুধু টাইমার শেষে, একবারই
                sendFileRequest(activeFileId, true);
            }

            // 🛡️ অ্যান্টি-বাইপাস মূল চেক: ইউজার অ্যাড থেকে অ্যাপে ফিরে এলেই চেক হয় (visibility + focus — দুই সংকেতেই) —
            // পুরো wait সেকেন্ড অ্যাডে থাকলে ভেরিফাই চালু হয়, আগে ফিরলে স্পষ্ট এলার্ট + আবার শুরু থেকে অ্যাড দেখতে হবে
            function adUserReturned() {
                if (adStartTime === 0) return;
                /* 🆕 ২১শ রাউন্ড (স্ক্রিনশট-৫-এর ভুয়া মেসেজের মূল-ফিক্স): adReturnTrigger অটো-ডেলিভারি
                   চালু করে দিলে (adAutoTriggered=true) — এরপর আসা focus/visibility ইভেন্টে আর
                   "⚠️ আপনি সময়ের আগেই ফিরে এসেছেন!" এলার্ট দেখানো হবে না। আগে এই গার্ড ছিল না:
                   ফাইল চলে যাওয়ার পরেও ভুয়া সতর্কতা পপআপ হত (মালিক: "ফাইল পেয়ে গেছে, বাট ওই
                   মেসেজটা দেখতেছে — বিভ্রান্তকর")। অটো-ডেলিভারি = সময় পূর্ণ = কোনো সতর্কতা নয়। */
                if (adAutoTriggered) return;
                if (adAwayStart !== null) { adAwayMs += Date.now() - adAwayStart; adAwayStart = null; }
                sendGateBeat('back');  // 📡 সার্ভারকে "ফিরে এসেছি" জানানো — আসল অ্যাড-টাইম জমা হলো
                // ⏱️ কোন গেট চলছে সেই টাইমারই: Watch Now গেট → gateWaitSec (৫), ডাউনলোড গেট → ad_wait (১০)
                // 🆕 মালিকের ১৫শ রাউন্ড: **হুবহু আগের (রিপো) ফ্লো** — ক্লায়েন্ট-হিসাব + সতর্ক-টোস্ট + মোডাল খোলা থাকবে
                const activeWait = gateGateId ? gateWaitSec : adSettings.ad_wait;
                const remain = Math.max(0, Math.ceil((activeWait * 1000 - adTotalAway()) / 1000));
                if (remain <= 0) {
                    // ✅ পুরো সময় অ্যাডে ছিল → আগের ফ্লো: কোনো বাটন নেই, সাথে সাথে অটো-অ্যাকশন
                    if (gateGateId) {  // ডিপ-লিঙ্ক গেট → সরাসরি ফাইলের পেজ
                        if (gateTimer) { clearInterval(gateTimer); gateTimer = null; }
                        gateAutoVerify();
                    } else {           // ডাউনলোড গেট → সরাসরি "Sending File..." + ফাইল
                        if (adCountdownTimer) { clearInterval(adCountdownTimer); adCountdownTimer = null; }
                        autoSendAfterAd();
                    }
                    // 📳 ফিরে এলে আর কোনো ভাইব্রেট/মেসেজ নেই — ফাইল নিজে নিজেই চলে আসবে
                } else {
                    // ⚠️ আগে ফিরে এসেছে — স্পষ্ট টোস্ট + সতর্ক-বার্তা মোডাল খোলা থাকবে (আগের সিস্টেম, ✓-স্ক্রিনশট)
                    // 📳 এখানে কোনো ভাইব্রেশন নেই (মালিকের নির্দেশ) — ঝাঁকুনি শুধু টাইমার শেষে, সার্ভারের 🔔 মেসেজে
                    const msg = `⚠️ আপনি সময়ের আগেই ফিরে এসেছেন! বিজ্ঞাপন পুরো ${activeWait} সেকেন্ড থাকতে হবে। (${remain}s বাকি ছিল) — আবার অ্যাড খুলে দেখুন।`;
                    if (gateGateId) { dlResetGate(); }
                    else { resetAdModal(); }
                    tg.showAlert(msg);
                }
            }

            document.addEventListener('visibilitychange', function() {
                if (adStartTime === 0) return;  // অ্যাড ফেজ চলছে না
                if (document.hidden) { adAwayStart = Date.now(); adWasHidden = true; sendGateBeat('away'); }
                else { adUserReturned(); }
            });
            // 🖥️ PC-ফিক্স: এক্সটার্নাল ব্রাউজারে অ্যাড খুললে টেলিগ্রাম উইন্ডো hidden হয় না — blur/focus-ই আসল সংকেত।
            // এই দুটো লিসেনারের কারণে PC-তেও সময় সার্ভারে জমা হয় আর আগে-ফিরলে "আবার চেষ্টা করুন" মেসেজ দেখায়।
            window.addEventListener('blur', function() {
                if (adStartTime === 0) return;
                if (adAwayStart === null) { adAwayStart = Date.now(); adWasHidden = true; sendGateBeat('away'); }
            });
            window.addEventListener('focus', function() {
                if (adStartTime === 0) return;
                if (adAwayStart !== null) { adUserReturned(); }
            });

            // 📡 সেন্ডিং-ফ্লো: ফাইল সার্ভার থেকেই ইউজারের বট চ্যাটে ডেলিভারি হয়ে যায় (/api/send) —
            // তারপর এই ডিপ-লিংক দিয়ে বট অটোমেটিক ইউজারকে বট-চ্যাটে নিয়ে যায় (ফাইল সামনেই থাকে)
            let botFileLink = 'https://t.me/' + BOT_USERNAME;
            // 🤖 বটে অটো-রিডাইরেক্ট — ক্লিক ছাড়াই সরাসরি বট চ্যাট খুলে যাবে (ফাইল আগেই বটে
            // ডেলিভারি হয়ে থাকে), সাথে মিনি অ্যাপ পেজটাও বন্ধ হয়ে ইউজার বটেই থাকবে
            /* 🔗 বটে নেওয়ার ডিপ-লিংক: ওয়েবভিউতে t.me-লিংক খুললে টেলিগ্রাম 'START Movie Box' ওয়েব-পেজ দেখায় কিন্তু চ্যাটে ঢোকে না —
               তাই আগে tg://resolve (সরাসরি বট-চ্যাটে ঢোকে), না হলে tg.openTelegramLink, শেষ ফলব্যাক নতুন-ট্যাব */
            function openBotDeep(httpsUrl) {
                let tgUrl = httpsUrl;
                try { const u = new URL(httpsUrl); const dom = u.pathname.replace('/', ''); const st = u.searchParams.get('start') || u.searchParams.get('startapp'); tgUrl = 'tg://resolve?domain=' + dom + (st ? '&start=' + st : ''); } catch(e) {}
                try { window.location.href = tgUrl; } catch(e) {}
                setTimeout(function(){ try { if (tg.openTelegramLink) { tg.openTelegramLink(httpsUrl); } else { window.open(httpsUrl, '_blank'); } } catch(e) { try { window.open(httpsUrl, '_blank'); } catch(e2) {} } }, 800);
            }
            // 🔇 "বটে যান" ক্লিকে কোনো ভাইব্রেশন নেই (মালিকের চূড়ান্ত নির্দেশ — ফাইল নেওয়ার সময় ফোন কাঁপবে না)।
            // ছোট ৩৫০ms অপেক্ষা রাখা হয়েছে — ক্লিক-ফিডব্যাক থেকে সরাসরি বট-চ্যাট খোলে (ফাইল আগেই বটে ডেলিভারি হয়ে থাকে)।
            function openBotForFile() { setTimeout(function(){ openBotDeep(botFileLink); setTimeout(function(){ try { tg.close(); } catch(e) {} }, 900); }, 350); }

            // 📡 সেন্ডিং-স্ক্রিন হেল্পার: ফাইল পাঠানোর সময় পুরো স্ক্রিনে "Sending File..." দেখায় (মালিকের স্ক্রিনশট অনুযায়ী)
            function showSending() { const ov = document.getElementById('sendingOverlay'); if (!ov) return; document.getElementById('sendingOpenBtn').style.display = 'none'; document.getElementById('sendingTitle').innerText = 'Sending File...'; document.getElementById('sendingSub').innerText = 'Please wait, video is going to your bot inbox!'; ov.style.display = 'flex'; }
            function hideSending() { const ov = document.getElementById('sendingOverlay'); if (ov) ov.style.display = 'none'; }

            let sendFileRetryN = 0;  // 🛠 অটো-রিট্রাই কাউন্টার (নেটওয়ার্ক-ফেলে ২ রাউন্ড পর্যন্ত)
            async function sendFileRequest(fileId, fromGate) {
                showSending();  // 📡 অ্যাডের কাউন্টডাউন শেষ হতেই / ডাউনলোড চাপতেই সাথে সাথে "Sending File..." স্ক্রিন
                try {
                    // 🛠 নেটওয়ার্ক-রিট্রাই: ৫ বার পর্যন্ত চুপচাপ চেষ্টা — নেট একটু নাড়লেই সতর্কতা-মোডালে ফেলে রাখা বন্ধ
                    const data = await _fetchJsonRetry('/api/send', {userId: uid, movieId: fileId, initData: INIT_DATA}, 5);
                    sendFileRetryN = 0;
                    if (data.ok) {
                        /* 🛠 ডেলিভারি সফল = ফাইল আনলকড — বাটনের তালা সাথে সাথে খোলা (সব-ফাইল ডেলিভারিতে সবগুলো) */
                        try { markFilesUnlocked([String(fileId)].concat(data.all_files ? (activeDetailMovie.files || []).map(function(f) { return f.id; }) : [])); } catch(eM) {}
                        // ✅ ফাইল বট-ইনবক্সে চলে গেছে → সরাসরি বট-চ্যাটে নিয়ে যাওয়া হবে + মিনি অ্যাপ অটো-ক্লোজ।
                        // 🔗 ডিপ-লিংকে কোনো ?start= পে-লোড নেই — চ্যাটের ইনপুটে "/start f_..." কমান্ড আর দেখা যাবে না
                        // (মালিকের নির্দেশ)। ফাইল আগেই /api/send দিয়ে ডেলিভারি হয়ে গেছে — ইউজার বট-চ্যাটে
                        // ঢুকলেই ফাইলটা সামনে থাকবে, কোনো কমান্ড/বাটন-চাপ লাগবে না।
                        botFileLink = 'https://t.me/' + BOT_USERNAME;
                        document.getElementById('sendingTitle').innerText = '✅ File Sent!';
                        document.getElementById('sendingSub').innerText = 'Taking you to your bot inbox...';
                        fetchUserInfo();
                        setTimeout(function() { openBotForFile(); }, 1000);
                        // 🛡️ ফলব্যাক: কোনো কারণে অটো-রিডাইরেক্ট না হলে ৩ সেকেন্ড পর ম্যানুয়াল "Open Bot" বাটন জেগে ওঠে
                        setTimeout(function() { const ob = document.getElementById('sendingOpenBtn'); if (ob && document.getElementById('sendingOverlay').style.display !== 'none') ob.style.display = 'inline-block'; }, 3200);
                    } else if (data.new_user) {
                        // 🆕 বটকে এখনো START করেননি — টেলিগ্রামের নিয়মে বট নিজে থেকে ফাইল পাঠাতে পারে না।
                        // সেন্ডিং-স্ক্রিন সরিয়ে "বটে যান" মোডাল: START চাপলেই ফাইলটা একা একা চলে আসবে (বট কোনো লেখা পাঠাবে না)।
                        hideSending();
                        document.getElementById('newUserBotLink').href = 'https://t.me/' + (data.bot_username || BOT_USERNAME) + '?start=' + data.movie_id;
                        document.getElementById('newUserModal').style.display = 'flex';
                    } else if (data.gate_required) {
                        /* 🛡️ ভেরিফাইড গেট নেই — অ্যাড-গেট মোডাল; অ্যালার্ট শুধু অ্যাড দেখা শেষ করে ফেল করলে */
                        hideSending();
                        if (fromGate) tg.showAlert('⚠️ অ্যাড ভেরিফিকেশন পাওয়া যায়নি! আবার অ্যাড দেখে চেষ্টা করুন।');
                        resetAdModal(); mountSquareSlot('adModalAdSlot', AD_300_CONF); document.getElementById('adModal').style.display = 'flex';
                    } else { hideSending(); tg.showAlert("⚠️ Failed!"); }
                } catch(e) {
                    /* 🛠 ফিক্স (মালিকের স্ক্রিনশট-১): নেটওয়ার্ক-ফেলে আর সতর্কতা-মোডালে ফেলে রাখা হয় না —
                       "Sending File..." স্ক্রিনেই থেকে ৪ সেকেন্ড পরে আরও ২ বার চুপচাপ চেষ্টা হবে;
                       ভেরিফাইড গেট/আনলক সার্ভারে ১৫ মিনিট থাকে — নেট ঠিক হতেই ফাইল চলে আসবে।
                       কোনো অবস্থাতেই ইউজারকে আবার অ্যাড দেখতে বাধ্য করা হবে না (অ্যাড দেখা শেষ = ফাইল পাওয়া নিশ্চিত) */
                    if (sendFileRetryN < 2) {
                        sendFileRetryN++;
                        setTimeout(function() { try { sendFileRequest(fileId, fromGate); } catch(e2) {} }, 4000);
                    } else {
                        sendFileRetryN = 0;
                        hideSending();
                        showToast('⏳ নেটওয়ার্ক একটু ধীর — কয়েক সেকেন্ড পরে ডাউনলোডে আবার ক্লিক করুন (অ্যাড আবার দেখতে হবে না)', false);
                    }
                }
            }
            async function loadFavorites() { const list = document.getElementById('movieListFav'); list.innerHTML = '<div class="skeleton"></div>'; try { const res = await fetch('/api/favs/' + uid); const data = await res.json(); userFavs = data.map(function(m) { return m._id; }); favMovies = data; list.innerHTML = data.length > 0 ? data.map(function(m, index) { return createMovieCard(m, index, 'fav'); }).join('') : '<p style="text-align:center; color:#64748b; padding:30px;">কোনো ফেভারিট নেই!</p>'; } catch(e) {} loadSavedList(); }
            /* 💾 সেভ লেটার লিস্ট (ডিটেইলস পেজ থেকে সেভ করা মুভিগুলো) */
            async function loadSavedList() { const list = document.getElementById('movieListSaved'); if (!list) return; list.innerHTML = '<div class="skeleton"></div>'; try { const res = await fetch('/api/web/saved/' + uid); const data = await res.json(); savedMovies = data; list.innerHTML = data.length > 0 ? data.map(function(m, index) { return createMovieCard(m, index, 'saved'); }).join('') : '<p style="text-align:center; color:#64748b; padding:30px;">সেভ করা কিছু নেই!</p>'; } catch(e) { list.innerHTML = ''; } }
            async function toggleFav(title, btnEl) { try { const res = await fetch('/api/fav/toggle', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({uid: uid, title: title, initData: INIT_DATA})}); const data = await res.json(); if(data.isFav) { btnEl.classList.add('active'); userFavs.push(title); } else { btnEl.classList.remove('active'); userFavs = userFavs.filter(function(t) { return t !== title; }); } } catch(e) {} }
            /* ═══════════════ 🎨 v2 নতুন ফিচার-সেটের JS (স্পটলাইট, আজকের আপলোড, হিস্ট্রি,
               আপকামিং+অ্যালার্ট, লাইভ সার্চ সাজেশন, মুভি রিকোয়েস্ট) — Surprise ট্যাব সরানো হয়েছে ═══════════════ */

            // ⏱ রিলেটিভ টাইম — "X মিনিট আগে" ধরনের টেক্সট (আপলোড সময় থেকে)
            function timeAgo(ts) {
                try {
                    if (!ts) return '';
                    let s = String(ts);
                    let d = new Date((s.endsWith('Z') || /[+\\-]\\d{2}:?\\d{2}$/.test(s)) ? s : s + 'Z');
                    if (isNaN(d.getTime())) return '';
                    let diff = Math.floor((Date.now() - d.getTime()) / 1000);
                    if (diff < 0) diff = 0;
                    if (diff < 60) return 'just now';
                    if (diff < 3600) return Math.floor(diff / 60) + ' minutes ago';
                    if (diff < 86400) return Math.floor(diff / 3600) + ' hours ago';
                    if (diff < 604800) return Math.floor(diff / 86400) + ' days ago';
                    return d.toLocaleDateString('en-GB', { day: 'numeric', month: 'long', year: 'numeric' });  /* 🛠 মালিকের রিকোয়েস্ট: তারিখ ইংরেজিতে — "7 December 2026" (টাইটেলগুলোও ইংরেজি) */
                } catch(e) { return ''; }
            }

            // 📅 পুরো তারিখ — "৬ ডিসেম্বর, ২০২৬" (আপলোডের তারিখ; টাইমের পাশে বসে)
            function bnFullDate(ts) {
                try {
                    if (!ts) return '';
                    let s = String(ts);
                    let d = new Date((s.endsWith('Z') || /[+\\-]\\d{2}:?\\d{2}$/.test(s)) ? s : s + 'Z');
                    if (isNaN(d.getTime())) return '';
                    return d.toLocaleDateString('en-GB', { day: 'numeric', month: 'long', year: 'numeric' });  /* 🛠 মালিকের রিকোয়েস্ট: তারিখ ইংরেজিতে — "7 December 2026" (টাইটেলগুলোও ইংরেজি) */
                } catch(e) { return ''; }
            }

            // 🆕 NEW ট্যাগ — আপলোডের ২৪ ঘণ্টার ভিতরে হলে দেখায়; একদিন পার হলে অটোমেটিক উঠে যায়
            function isNewUpload(m) {
                try {
                    if (!m || !m.created_at) return false;
                    let s = String(m.created_at);
                    let d = new Date((s.endsWith('Z') || /[+\\-]\\d{2}:?\\d{2}$/.test(s)) ? s : s + 'Z');
                    if (isNaN(d.getTime())) return false;
                    return (Date.now() - d.getTime()) < 86400000;
                } catch(e) { return false; }
            }

            // 📺 কোয়ালিটি পিল — ফাইল-কোয়ালিটি থেকে "480p • 720p • 1080p" ধরনের স্ট্রিং
            /* 🆕 সিরিজের EP-রেঞ্জ লেবেল: [EP 135, EP 136, …] → "EP 135-140" (একটা হলে "EP 135");
               EP-টোকেন না থাকলে null — মুভির কোয়ালিটি-পিল আগের মতোই (মালিকের নির্দেশ) */
            function epRangeLabel(quals) {
                try {
                    let eps = [];
                    (quals || []).forEach(function(q) {
                        if (!q) return;
                        let mm = String(q).match(/^(?:EP|AP|Episode)\\s*[._\\-#]?\\s*0*(\\d{1,4})(?:\\s*[-–]\\s*0*(\\d{1,4}))?$/i);
                        if (mm) { eps.push(parseInt(mm[1], 10)); if (mm[2]) eps.push(parseInt(mm[2], 10)); }
                    });
                    if (!eps.length) return null;
                    eps.sort(function(a, b) { return a - b; });
                    return (eps[0] === eps[eps.length - 1]) ? ('EP ' + eps[0]) : ('EP ' + eps[0] + '-' + eps[eps.length - 1]);
                } catch(e) { return null; }
            }

            function qualityPillsFrom(quals, fallback) {
                try {
                    let all = (quals || []).concat([fallback || '']);
                    /* 🆕 সিরিজের এপিসোড-ফাইল থাকলে কার্ডে "EP 135-140"-স্টাইল রেঞ্জ-পিল দেখায় —
                       মুভি পোস্টারে যেমন 480p • 720p • 1080p দেখায়, সিরিজে সেটা না থাকায়
                       মালিকের নির্দেশে EP-রেঞ্জ যোগ করা হয়েছে (DB-তে আপলোড করা সব EP থেকে হিসাব) */
                    let epLbl = epRangeLabel(all);
                    let set = [];
                    all.forEach(function(q) {
                        if (!q) return;
                        let mm = String(q).match(/^(\\d{3,4})p$/i);
                        if (mm) { let v = mm[1] + 'p'; if (set.indexOf(v) === -1) set.push(v); }
                    });
                    let parts = [];
                    if (epLbl) parts.push(epLbl);
                    if (set.length) {
                        set.sort(function(a, b) { return parseInt(a) - parseInt(b); });
                        parts.push(set.slice(-3).join(' • '));
                    }
                    return parts.join(' • ');
                } catch(e) { return ''; }
            }

            // 📌 পিন করা মুভি স্লাইডার — অ্যাডমিন প্যানেল থেকে পিন করা সর্বোচ্চ ৫টা;
            // হরাইজন্টাল সোয়াইপ (আঙুল টেনে একটার পর একটা) + পুরো কার্ডে ক্লিক করলেই মুভি পেজ খোলে
            async function loadPinned() {
                try {
                    const res = await fetch('/api/pinned');
                    const movies = await res.json();
                    renderSpotlight(movies);
                } catch(e) {}
            }
            function renderSpotlight(movies) {
                const wrap = document.getElementById('spotlightWrap');
                const box = document.getElementById('spotlightSlider');
                if (!wrap || !box) return;
                const top = (movies || []).slice(0, 5);
                if (!top.length) { wrap.style.display = 'none'; return; }
                wrap.style.display = 'block';  // 🛠 ফিক্স: র‍্যাপার HTML-এ display:none দিয়ে শুরু — ডেটা থাকলে দেখাতেই হবে
                window.__spotMovies = top;
                box.innerHTML = top.map(function(m, i) {
                    /* 🎨 ফ্রেন্ড-স্টাইল ফ্ল্যাট স্পটলাইট: পোস্টার (ব্যাজ + কোয়ালিটি-পিল সহ) → নিচে টাইটেল +
                       ছোট কমপ্যাক্ট "Watch" পিল + মেটা লাইন — কোনো বড় বাটন/বক্স নেই */
                    const catList = (m.categories || []).map(function(c) { return c === 'Adult Content' ? '18+' : c; });
                    const pills = qualityPillsFrom((m.files || []).map(function(f) { return f.quality; }), m.quality);
                    const metaBits = [];
                    if (catList.length) metaBits.push(escHtml(catList[0]));
                    if (m.views) metaBits.push('👁 ' + m.views);
                    if (timeAgo(m.created_at)) metaBits.push(timeAgo(m.created_at));
                    return '<div class="spot-card" onclick="spotOpen(' + i + ')">' +
                        '<div class="spot-imgwrap">' +
                        '<img src="/api/image/' + m.photo_id + '" loading="lazy" alt="' + escHtml(m.title) + '">' +
                        '<div class="spot-badge">📌 #' + (i + 1) + ' PINNED</div>' +
                        (pills ? '<div class="quality-pills"><i class="fa-solid fa-film"></i> ' + pills + '</div>' : '') +
                        '</div>' +
                        '<div class="spot-below">' +
                        '<div class="spot-titlerow">' +
                        '<div class="spot-title">' + escHtml(m.title) + '</div>' +
                        '<div class="spot-watch"><i class="fa-solid fa-play"></i> Watch</div>' +
                        '</div>' +
                        (metaBits.length ? '<div class="spot-meta">' + metaBits.join(' • ') + '</div>' : '') +
                        '</div></div>';
                }).join('');
                spotSetupDots(top.length);
                startSpotAuto();
            }
            function spotOpen(i) { const m = (window.__spotMovies || [])[i]; if (!m) return; openDetail(-1, 'spotlight', m); }
            /* 🎠 অটো-স্লাইড + ‹ › অ্যারো + ডট-নেভিগেশন (মালিকের নির্দেশে ফিরে এলো):
               স্লাইডার নিজে নিজে ৪ সেকেন্ড পরপর স্লাইড হয়; ইউজার আঙুল দিলে থামে,
               ছেড়ে দিলে আবার চলে; অ্যারো/ডট চেপে সামনে-পিছে নেওয়া যায় */
            let spotAutoTimer = null; let spotTouching = false;
            function spotStep() {
                const box = document.getElementById('spotlightSlider');
                if (!box || !box.clientWidth) return 1;
                return box.clientWidth + 10; /* কার্ড ১০০% উইডথ + ১০px গ্যাপ */
            }
            function spotCurIdx() {
                const box = document.getElementById('spotlightSlider');
                if (!box) return 0;
                return Math.round(box.scrollLeft / spotStep());
            }
            function spotDotsSync(idx) {
                const dots = document.querySelectorAll('#spotDots .spot-dot');
                dots.forEach(function(d, i) { d.classList.toggle('on', i === idx); });
            }
            function spotSetupDots(n) {
                const dw = document.getElementById('spotDots'); if (!dw) return;
                let html = '';
                for (let i = 0; i < n; i++) html += '<button class="spot-dot' + (i === 0 ? ' on' : '') + '" onclick="event.stopPropagation(); spotGo(' + i + ')" aria-label="স্লাইড ' + (i + 1) + '"></button>';
                dw.innerHTML = html;
            }
            function spotMove(dir) {
                const n = (window.__spotMovies || []).length; if (!n) return;
                const idx = ((spotCurIdx() + dir) % n + n) % n;
                spotGo(idx);
            }
            function spotGo(idx) {
                const box = document.getElementById('spotlightSlider');
                const n = (window.__spotMovies || []).length; if (!box || !n) return;
                idx = Math.max(0, Math.min(n - 1, idx));
                box.scrollTo({ left: idx * spotStep(), behavior: 'smooth' });
                spotDotsSync(idx);
            }
            function startSpotAuto() {
                clearInterval(spotAutoTimer);
                spotAutoTimer = setInterval(function() {
                    if (spotTouching || document.hidden) return;
                    const box = document.getElementById('spotlightSlider');
                    const n = (window.__spotMovies || []).length;
                    if (!box || !n || !box.clientWidth) return;
                    let idx = spotCurIdx() + 1;
                    if (idx >= n || box.scrollLeft + box.clientWidth >= box.scrollWidth - 10) idx = 0;
                    box.scrollTo({ left: idx * spotStep(), behavior: 'smooth' });
                    spotDotsSync(idx);
                }, 4000);
                const box = document.getElementById('spotlightSlider');
                if (box) {
                    box.addEventListener('touchstart', function() { spotTouching = true; }, { passive: true });
                    box.addEventListener('touchend', function() { setTimeout(function() { spotTouching = false; }, 2500); }, { passive: true });
                    box.addEventListener('scroll', function() { spotDotsSync(Math.min((window.__spotMovies || []).length - 1, spotCurIdx())); }, { passive: true });
                }
            }

            // 🔥 ২৪ ঘণ্টা টপ — ফুল-লিস্ট পেজ
            function showTrendAll() {
                const list = trendingMovies || [];
                if (!list.length) { tg.showAlert('⚠️ এখনো ট্রেন্ডিং ডেটা জমেনি!'); return; }
                currentViewMovies = list;
                switchTab('trendAll');
                document.getElementById('movieListTrendAll').innerHTML = list.map(function(m, index) { return createMovieCard(m, index, 'home'); }).join('');
            }

            // 🆕 আজকের আপলোড — হোম-স্ট্রিপ + ফুল-লিস্ট পেজ
            let todayMovies = [];
            async function loadToday() {
                try {
                    const res = await fetch('/api/movies/today');
                    todayMovies = await res.json();
                    const wrap = document.getElementById('todaySectionWrap');
                    const box = document.getElementById('todaySlider');
                    if (!todayMovies.length) { if (wrap) wrap.style.display = 'none'; return; }
                    window.__todayMovies = todayMovies;
                    // 🆕 আজকের আপলোড কাউন্ট-ব্যাজ: আজ কয়টা মুভি/সিরিজ আপলোড হলো — সার্ভার মোট সংখ্যা
                    //    X-Total-Count হেডারে পাঠায়; নতুন আপলোড হলেই রিলোডে অটোমেটিক বেড়ে যায় (৫ → ৬ → ১৫)
                    const badge = document.getElementById('todayCountBadge');
                    if (badge) {
                        let tn = parseInt(res.headers.get('X-Total-Count') || '', 10);
                        if (!tn || isNaN(tn) || tn < todayMovies.length) tn = todayMovies.length;
                        badge.innerText = bnDigit(tn) + 'টি';
                        badge.style.display = 'inline-block';
                    }
                    box.innerHTML = todayMovies.map(function(m, i) {
                        return '<div class="mini-card" onclick="openDetail(-1, \\'today\\', window.__todayMovies[' + i + '])">' +
                            '<img src="/api/image/' + m.photo_id + '" loading="lazy" alt="' + m.title + '">' +
                            (isNewUpload(m) ? '<div class="mini-new">NEW</div>' : '') +
                            '<div class="mini-title">' + m.title + '</div>' +
                            '<div class="mini-meta">👁 ' + (m.views || 0) + (timeAgo(m.created_at) ? ' • ' + timeAgo(m.created_at) : '') + '</div>' +
                            '</div>';
                    }).join('');
                    wrap.style.display = 'block';
                    startAutoSlider('todaySlider');  // 🎞 আজকের আপলোডেও অটো-স্লাইডার (ট্রেন্ডিং-এর মতো; হাতে টানাও চলবে)
                } catch(e) {}
            }
            function showTodayAll() {
                if (!todayMovies.length) { tg.showAlert('⚠️ আজ এখনো কোনো মুভি আপলোড হয়নি!'); return; }
                currentViewMovies = todayMovies;
                switchTab('today');
                // 🆕 ফুল-লিস্ট পেজের টাইটেলেও আজকের মোট আপলোড-কাউন্ট (বাংলা সংখ্যায়)
                const tEl = document.getElementById('todayAllTitle');
                if (tEl) tEl.innerText = '🆕 আজকের আপলোড (' + bnDigit(todayMovies.length) + 'টি)';
                document.getElementById('movieListToday').innerHTML = todayMovies.map(function(m, index) { return createMovieCard(m, index, 'home'); }).join('');
            }

            // 🕒 দেখার হিস্ট্রি — হোম-স্ট্রিপ + ফুল ট্যাব + অ্যানিমেটেড ক্লিয়ার
            let historyMovies = [];
            async function loadHistory() {
                try {
                    const res = await fetch('/api/web/history/' + uid);
                    historyMovies = await res.json();
                    renderHistoryStrip(); renderHistoryTab();
                } catch(e) {}
            }
            function histCardHTML(m, i, wide) {
                const pills = qualityPillsFrom((m.files || []).map(function(f) { return f.quality; }), m.quality);
                /* 🆕 ১৬শ রাউন্ড (স্ক্রিনশট-৬, বন্ধুর বটের মতো): আনলক-করা পোস্টে "🔒 UNLOCKED" ব্যাজ —
                   ইউজার যেগুলো আনলক করেছে সাথে সাথে চিনে ফেলবে; ক্লিক করলে ডিটেইল খুলবে, আনলকড
                   কোয়ালিটিতে ক্লিক করলে ফাইল সরাসরি চলে আসবে */
                const badge = m.unlocked ? '<div class="hist-badge" style="background:linear-gradient(90deg,#F59E0B,#F97316); color:#fff;">🔒 UNLOCKED</div>' : '<div class="hist-badge">🎬 WATCHED</div>';
                return '<div class="hist-card" style="' + (wide ? 'min-width:100%; max-width:100%;' : '') + '" onclick="openDetail(-1, \\'history\\', window.__histMovies[' + i + '])">' +
                    '<div style="position: relative;">' +
                    '<img src="/api/image/' + (m.photo_id || '') + '" loading="lazy">' +
                    badge +
                    (pills ? '<div class="quality-pills"><i class="fa-solid fa-film"></i> ' + pills + '</div>' : '') +
                    '</div>' +
                    '<div class="hist-body">' +
                    '<div class="hist-title">' + m.title + '</div>' +
                    '<div class="hist-meta"><span>👁 ' + (m.views || 0) + (bnFullDate(m.created_at) ? ' • ' + bnFullDate(m.created_at) : '') + '</span><span class="hist-watch">Watch Now →</span></div>' +
                    '</div></div>';
            }
            function renderHistoryStrip() {
                const wrap = document.getElementById('historyStripWrap');
                const box = document.getElementById('historyStrip');
                if (!wrap || !box) return;
                if (!historyMovies.length) { wrap.style.display = 'none'; box.innerHTML = ''; return; }
                window.__histMovies = historyMovies;
                box.innerHTML = historyMovies.map(function(m, i) { return histCardHTML(m, i, false); }).join('');
                wrap.style.display = 'block';
            }
            function renderHistoryTab() {
                const list = document.getElementById('movieListHistory');
                if (!list) return;
                // 🆕 হিস্ট্রি-কাউন্ট (মালিকের নির্দেশ): "আপনার হিস্ট্রি — মোট Xটি" — ক্লিয়ার করলে ০ দেখাবে
                const cnt = document.getElementById('histCountNum');
                if (cnt) cnt.innerText = bnDigit(historyMovies.length);
                if (!historyMovies.length) { list.innerHTML = '<p style="text-align:center; color:#64748b; padding:30px;">এখনো কোনো হিস্ট্রি নেই! মুভি দেখা শুরু করুন 🎬</p>'; return; }
                window.__histMovies = historyMovies;
                list.innerHTML = historyMovies.map(function(m, i) { return histCardHTML(m, i, true); }).join('');
            }
            async function clearHistory(btn) {
                if (!historyMovies.length) { tg.showAlert('হিস্ট্রি আগেই খালি! 🧹'); return; }
                const doClear = async function() {
                    try { await fetch('/api/web/history/' + uid, { method: 'DELETE' }); } catch(e) {}
                    document.querySelectorAll('#historyStrip .hist-card, #movieListHistory .hist-card').forEach(function(el, idx) {
                        setTimeout(function() { el.style.opacity = '0'; el.style.transform = 'scale(.88)'; }, idx * 45);
                    });
                    setTimeout(function() { loadHistory(); }, Math.min(historyMovies.length * 45 + 380, 1300));
                };
                try {
                    if (tg.showConfirm) tg.showConfirm('সব দেখার হিস্ট্রি মুছে ফেলবেন?', function(ok) { if (ok) doClear(); });
                    else if (confirm('সব দেখার হিস্ট্রি মুছে ফেলবেন?')) doClear();
                } catch(e) { doClear(); }
            }

            // 📅 আসন্ন মুভি ক্যাটালগ + 🔔 অ্যালার্ট সিস্টেম
            let myAlerts = [];
            let upcActiveFilter = 'all';
            async function loadMyAlerts() { try { const res = await fetch('/api/alerts/' + uid); myAlerts = await res.json(); } catch(e) { myAlerts = []; } }
            async function loadUpcomingBanner() {
                try {
                    const res = await fetch('/api/upcoming');
                    const rows = await res.json();
                    window.__upcAll = rows || [];
                    const b = document.getElementById('upcBanner');
                    if (rows.length && b) { document.getElementById('upcBannerCount').innerText = rows.length + 'টা আসন্ন নতুন মুভি'; b.classList.add('show'); }
                } catch(e) {}
            }
            function openUpcModal() { document.getElementById('upcModal').style.display = 'flex'; loadUpcCatalog(); }
            /* 🆕 ইউনিফাইড আপকামিং ক্যাটালগ: অ্যাডমিন-যোগ করা মুভি + TMDB লাইভ আপকামিং — সব একসাথে,
               ভাষা-ভিত্তিক ক্যাটাগরি চিপে ফিল্টার (বাংলা/হিন্দি/তামিল/তেলেগু/মালয়ালম/কন্নড়/ইংরেজি/কোরিয়ান) */
            function upcUnifiedList() {
                const adm = (window.__upcAll || []).map(function(r) {
                    return { key: String(r._id), title: r.title || '', date: (r.release_date || '').slice(0, 10), img: '/api/image/' + (r.photo_id || ''), lang: upcLangKeyOf(r.title), diff: null };
                });
                const tm = (window.__tmdbAll || []).map(function(m) {
                    return { key: 'tmdb_' + m.id, title: m.title || '', date: m.release_date || '', img: 'https://image.tmdb.org/t/p/w342' + (m.poster_path || ''), lang: m.original_language || '', diff: m.diffDays };
                });
                return adm.concat(tm);
            }
                        /* 🏷️ অ্যাডমিন আপকামিং টাইটেল থেকে ভাষা চেনা — প্রতিটা ভাষা আলাদা ক্যাটাগরিতে যাবে */
            function upcLangKeyOf(title) {
                const t = (title || '').toLowerCase();
                if (/(bangla|bengali|বাংলা)/.test(t)) return 'bn';
                if (/(tamil|তামিল)/.test(t)) return 'ta';
                if (/(telugu|তেলেগু)/.test(t)) return 'te';
                if (/(malayalam|মালয়ালম)/.test(t)) return 'ml';
                if (/(kannada|কন্নড)/.test(t)) return 'kn';
                if (/(punjabi|পাঞ্জাবি)/.test(t)) return 'pa';
                if (/(korean|কোরিয়ান)/.test(t)) return 'ko';
                if (/(english|hollywood|ইংরেজি)/.test(t)) return 'en';
                if (/(hindi|south|হিন্দি|সাউথ|dubbed)/.test(t)) return 'hi';
                return '';
            }
            /* 🗂️ ফ্রেন্ড-স্টাইল গ্রুপিং: বাংলা / হিন্দি / হিন্দি-সাউথ / ইংলিশ / কোরিয়ান / অন্যান্য — চিপে মুট সংখ্যাসহ দেখানো হয় */
            function upcGroupOf(r) {
                const L = r.lang || '';
                if (L === 'bn') return 'bangla';
                if (L === 'hi') return 'hindi';
                if (L === 'ko') return 'korean';
                if (['ta','te','ml','kn','pa','mr','gu','ur'].indexOf(L) !== -1) return 'south';
                if (L === 'en') return 'english';
                return 'other';
            }
            const UPC_GROUP_ORDER = ['all', 'bangla', 'hindi', 'south', 'english', 'korean', 'other'];
            const UPC_GROUP_META = {
                all:     { label: '✨ সব' },
                bangla:  { label: '🇧🇩 বাংলা' },
                hindi:   { label: '🇮🇳 হিন্দি' },
                south:   { label: '🇮🇳 হিন্দি/সাউথ' },
                english: { label: '🌐 ইংলিশ' },
                korean:  { label: '🇰🇷 কোরিয়ান' },
                other:   { label: '🎬 অন্যান্য' }
            };
            const UPC_LANG_LABEL = { bn: '🇧🇩 বাংলা', hi: '🇮🇳 হিন্দি', ta: '🇮🇳 তামিল', te: '🇮🇳 তেলেগু', ml: '🇮🇳 মালয়ালম', kn: '🇮🇳 কন্নড', pa: '🇮🇳 পাঞ্জাবি', en: '🌐 ইংরেজি', ko: '🇰🇷 কোরিয়ান' };
            function upcCardLangLabel(r) { return UPC_LANG_LABEL[r.lang] || UPC_GROUP_META[upcGroupOf(r)].label; }
            async function loadUpcCatalog() {
                document.getElementById('upcGrid').innerHTML = '<div style="grid-column:1/-1; text-align:center; color:#64748b; padding:20px;">লোড হচ্ছে...</div>';
                try {
                    const res = await fetch('/api/upcoming');
                    window.__upcAll = await res.json();
                } catch(e) { window.__upcAll = window.__upcAll || []; }
                renderUpcGrid();
            }
            /* 🏷️ চিপ-ক্লিক: গ্রুপ-ইন্ডেক্স থেকে কী অ্যাক্টিভ হবে */
            function upcFilterIdx(gi) { upcActiveFilter = UPC_GROUP_ORDER[gi] || 'all'; renderUpcGrid(); }
            function upcCountdown(dateStr) {
                try {
                    if (!dateStr) return '';
                    const d = new Date(dateStr); d.setHours(0, 0, 0, 0);
                    const t = new Date(); t.setHours(0, 0, 0, 0);
                    const diff = Math.ceil((d - t) / 86400000);
                    if (isNaN(diff)) return '';
                    if (diff <= 0) return '🔥 Already released!';
                    if (diff === 1) return '⚡ Releasing tomorrow!';
                    return '⏰ ' + diff + ' days left';
                } catch(e) { return ''; }
            }
            /* ⏳ কাউন্টডাউন টেক্সট — অ্যাডমিন আইটেমে তারিখ থেকে, TMDB আইটেমে diffDays থেকে */
            function upcCountdownTxt(dateStr, diff) {
                if (diff != null) {
                    if (diff <= 0) return '🔥 Releasing today!';
                    if (diff === 1) return '⚡ Releasing tomorrow!';
                    return '⏰ ' + diff + ' days left';
                }
                return upcCountdown(dateStr);
            }
            /* 👑 King (শাহরুখ খান) সবার আগে — হিন্দি ক্যাটাগরি ও সব-লিস্টের একদম সামনে থাকবে (মালিকের নির্দেশ) */
            function upcIsKing(r) {
                const t = (r.title || '').trim().toLowerCase();
                if (upcGroupOf(r) !== 'hindi') return false;
                if (t === 'king') return true;
                /* "King (2026)", "King: ...", "King - ..." — কিন্তু "King of Kotha" না */
                return t.indexOf('king (') === 0 || t.indexOf('king:') === 0 || t.indexOf('king -') === 0;
            }
            function renderUpcGrid() {
                const all = upcUnifiedList();
                /* 🏷️ চিপ সেট: গ্রুপ-ভিত্তিক + প্রতিটাতে মুট সংখ্যা (ফ্রেন্ডের বয়ের মতো) */
                const counts = { all: all.length, bangla: 0, hindi: 0, south: 0, english: 0, other: 0 };
                all.forEach(function(r) { counts[upcGroupOf(r)]++; });
                const chipsBox = document.getElementById('upcChips');
                if (chipsBox) {
                    chipsBox.innerHTML = UPC_GROUP_ORDER.map(function(g) {
                        const on = (upcActiveFilter === g) ? ' active' : '';
                        return '<button class="upc-chip' + on + '" onclick="upcFilterIdx(' + UPC_GROUP_ORDER.indexOf(g) + ')">' + UPC_GROUP_META[g].label + ' <b>' + counts[g] + '</b></button>';
                    }).join('');
                }
                let list = (upcActiveFilter === 'all') ? all.slice() : all.filter(function(r) { return upcGroupOf(r) === upcActiveFilter; });
                list.sort(function(a, b) {
                    const da = a.date ? new Date(a.date).getTime() : Infinity;
                    const db = b.date ? new Date(b.date).getTime() : Infinity;
                    return da - db;
                });
                /* 👑 King সবার আগে */
                const kings = list.filter(upcIsKing);
                if (kings.length) list = kings.concat(list.filter(function(r) { return !upcIsKing(r); }));
                const grid = document.getElementById('upcGrid');
                if (!list.length) { grid.innerHTML = '<div style="grid-column:1/-1; text-align:center; color:#64748b; padding:24px;">এই ক্যাটাগরিতে এখনো আপকামিং মুবি নেই!</div>'; return; }
                window.__upcList = list;
                grid.innerHTML = list.map(function(r, i) {
                    const on = myAlerts.indexOf(r.key) !== -1;
                    const label = upcCardLangLabel(r);
                    return '<div class="upc-card">' +
                        '<div class="upc-card-img"><img src="' + r.img + '" loading="lazy" onerror="this.style.opacity=0">' +
                        '<span class="upc-lang">' + label + '</span>' +
                        (r.date ? '<span class="upc-date">📅 ' + r.date + '</span>' : '') +
                        '</div>' +
                        '<div class="upc-body">' +
                        '<div class="upc-title">' + escHtml(r.title) + '</div>' +
                        '<div class="upc-count">' + upcCountdownTxt(r.date, r.diff) + '</div>' +
                        '<button class="upc-alert ' + (on ? 'on' : '') + '" onclick="upcAlertToggle(' + i + ')">' + (on ? '🔔 Alert অন আছে ✓' : '🔔 Alert অন করুন') + '</button>' +
                        '</div></div>';
                }).join('');
            }
            async function upcAlertToggle(i) {
                const r = (window.__upcList || [])[i]; if (!r) return;
                try {
                    const res = await fetch('/api/alert/toggle', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ initData: INIT_DATA, upc_id: r.key, title: r.title || '' }) });
                    const d = await res.json();
                    if (d && d.ok) {
                        if (d.on) { myAlerts.push(r.key); mbVibrate('success'); tg.showAlert('🔔 Alert অন করা হয়েছে! এই মুভিটা অ্যাপে আপলোড করা হওমাত্রই সাথে সাথে আপনার কাছে নোটিফিকেশন চলে যাবে। 🎬'); }
                        else { myAlerts = myAlerts.filter(function(x) { return x !== r.key; }); tg.showAlert('🔕 Alert বন্ধ করা হয়েছে।'); }
                        renderUpcGrid();
                    } else { tg.showAlert('⚠️ Alert সেভ করা যায়নি, আবার চেষ্টা করুন।'); }
                } catch(e) { tg.showAlert('⚠️ নেটওয়ার্ক সমস্যা!'); }
            }

            // 🔎 লাইভ সার্চ সাজেশন — ২-৩ অক্ষর লিখলেই পোস্টারসহ সাজেশন ড্রপডাউন
            let suggestTimer = null;
            function debounceSuggest(v, boxId) {
                clearTimeout(suggestTimer);
                const box = document.getElementById(boxId);
                if (!v || v.trim().length < 2) { if (box) box.style.display = 'none'; return; }
                suggestTimer = setTimeout(function() { fetchSuggest(v.trim(), boxId); }, 220);
            }
            async function fetchSuggest(q, boxId) {
                try {
                    const res = await fetch('/api/search/suggest?q=' + encodeURIComponent(q));
                    const data = await res.json();
                    renderSuggest(data.results || [], boxId);
                } catch(e) {}
            }
            function renderSuggest(rows, boxId) {
                const box = document.getElementById(boxId); if (!box) return;
                if (!rows.length) { box.style.display = 'none'; return; }
                window.__sugRows = rows;
                box.innerHTML = rows.map(function(r, i) {
                    return '<div class="sug-item" onclick="pickSuggest(' + i + ', \\'' + boxId + '\\')">' +
                        '<img src="/api/image/' + (r.photo_id || '') + '" loading="lazy">' +
                        '<div class="sug-txt">' +
                        '<div class="sug-title">' + (r.title || '') + '</div>' +
                        '<div class="sug-meta">' + ((r.qualities && r.qualities[0]) || r.quality || 'HD') + '</div>' +
                        '</div>' +
                        '<i class="fa-solid fa-circle-play sug-play"></i></div>';
                }).join('');
                box.style.display = 'block';
            }
            function pickSuggest(i, boxId) {
                const r = (window.__sugRows || [])[i]; if (!r) return;
                const box = document.getElementById(boxId); if (box) box.style.display = 'none';
                openDetail(-1, 'suggest', { title: r.title, photo_id: r.photo_id, quality: r.quality, year: r.year, categories: [], views: r.clicks || 0, files: r.doc_id ? [{ id: r.doc_id, quality: r.quality || 'Main' }] : [] });
            }
            function goSearchFromHome() {
                const v = document.getElementById('searchInput').value.trim();
                const hb = document.getElementById('suggestBoxHome'); if (hb) hb.style.display = 'none';
                document.getElementById('searchInputMain').value = v;
                switchTab('search');
                if (v) searchMovies(1);
            }

            // 📩 মুভি রিকোয়েস্ট — সরাসরি অ্যাডমিন প্যানেলে জমা হবে + বটে মেসেজ যাবে
            function openRequestModal() { document.getElementById('reqTitle').value = ''; document.getElementById('reqYear').value = ''; document.getElementById('reqModal').style.display = 'flex'; }

            // ==========================================
            // 💰 কয়েন-সিস্টেম + 🎁 মিষ্টি-গিফট-বক্স (মালিকের ৭ম রাউন্ড) — রেফারেন্স বটের আইডিয়া, আমাদের স্টাইল
            // ==========================================
            let coinState = null; let _lastFeedTs = '';
            function coinToast(msg, ok) { const t = document.createElement('div'); t.style.cssText = 'position:fixed;top:64px;left:50%;transform:translateX(-50%);z-index:5000;background:' + (ok ? 'rgba(16,185,129,0.95)' : 'rgba(220,38,38,0.95)') + ';color:#fff;font-weight:800;font-size:12px;padding:10px 16px;border-radius:999px;box-shadow:0 8px 22px rgba(0,0,0,.4);max-width:88%;text-align:center;'; t.innerText = msg; document.body.appendChild(t); setTimeout(() => t.remove(), 2600); }
            function _fmtCd(sec) { sec = Math.max(0, sec | 0); const h = (sec / 3600) | 0, m = ((sec % 3600) / 60) | 0, s = sec % 60; return String(h).padStart(2, '0') + ':' + String(m).padStart(2, '0') + ':' + String(s).padStart(2, '0'); }
            function _fmtCdLong(sec) { sec = Math.max(0, sec | 0); const d = (sec / 86400) | 0, h = ((sec % 86400) / 3600) | 0; return (d > 0 ? d + ' দিন ' : '') + h + ' ঘণ্টা পর'; }
            const VIP_PLANS_JS = [['1', '১ দিন (Starter)', 50], ['3', '৩ দিন (Popular 🔥)', 140], ['7', '৭ দিন (Weekly ⭐)', 310], ['30', '৩০ দিন (Monthly 👑)', 1100]];
            async function loadCoinPanel() {
                try {
                    const res = await fetch('/api/coins?uid=' + uid + '&initData=' + encodeURIComponent(INIT_DATA || ''));
                    coinState = await res.json();
                    if (!coinState || !coinState.ok) return;
                    const hb = document.getElementById('hdrCoinBal'); if (hb) hb.innerText = coinState.coins || 0;
                    // 🎁 হোম-ব্যানার (মালিকের ৮ম রাউন্ড): বক্স রেডি থাকলেই শুধু দেখাবে; ক্লেইম করলে টোটালি হাইড —
                    // "পরবর্তী বক্স কত ঘণ্টা পর" লেখা আর থাকবে না; ৭২ ঘণ্টা পর নিজে থেকেই আবার শো হবে
                    const gb = document.getElementById('giftBanner'), gs = document.getElementById('giftBannerSub'), gbtn = document.getElementById('giftBannerBtn');
                    if (gb) {
                        if (coinState.gift_ready) {
                            if (gs) gs.innerText = '৩ বক্স থেকে যেকোনো একটা খুলুন — ৫ থেকে ২০ কয়েন জিতে নিন!';
                            if (gbtn) { gbtn.style.display = ''; gbtn.disabled = false; }
                            gb.style.display = 'flex';
                        } else {
                            gb.style.display = 'none';  // 🙈 ক্লেইম হয়ে গেলে ব্যানার সম্পূর্ণ গায়েব
                        }
                    }
                    showGiftTicker(false);
                    if (document.getElementById('coinModal').style.display === 'flex') renderCoinModal();
                } catch (e) {}
            }
            // 🔥 লাইভ-টিকার (মালিকের ৮ম রাউন্ড): শেষ ক্লেইমের নাম সাথে সাথে ওঠে, ৫ সেকেন্ড পর গায়েব —
            // অল-টাইম রোটেশন নেই; অন্যের নতুন ক্লেইম টের পেতে ৩০ সেকেন্ডে একবার হালকা পোল
            function showGiftTicker(force) {
                const tk = document.getElementById('giftTicker'); if (!tk) return;
                const feed = (coinState && coinState.feed) || [];
                if (!feed.length) { tk.style.display = 'none'; return; }
                const ev = feed[0];  // সর্বশেষ ক্লেইমটাই দেখাবে
                if (!force && ev.ts === _lastFeedTs) return;  // এই ইভেন্ট আগেই দেখানো হয়ে গেলে আর না
                _lastFeedTs = ev.ts;
                tk.innerText = '🔥 ' + ev.name + ' মিষ্টি বক্স খুলে +' + ev.coins + ' কয়েন জিতেছে!';
                tk.style.display = 'block';
                clearTimeout(showGiftTicker._t);
                showGiftTicker._t = setTimeout(function () { tk.style.display = 'none'; }, 5000);  // ⏱ ৫ সেকেন্ড পরই গায়েব
            }
            setInterval(function () { if (coinState && coinState.ok) loadCoinPanel(); }, 30000);
            // ⏱ কুলডাউন ঘড়ি: প্রতি সেকেন্ডে লোকালি কমে — চিপ ভাসমান থাকে, শেষ হলে রিফ্রেশ
            setInterval(function () {
                if (!coinState || !coinState.ok) return;
                let changed = false;
                if (!coinState.bonus_ready && coinState.bonus_cd > 0) { coinState.bonus_cd--; if (coinState.bonus_cd <= 0) { coinState.bonus_ready = true; changed = true; } }
                if (!coinState.gift_ready && coinState.gift_cd > 0) { coinState.gift_cd--; if (coinState.gift_cd <= 0) { coinState.gift_ready = true; changed = true; } }
                const slot = document.getElementById('bonusSlot');
                if (slot && document.getElementById('coinModal').style.display === 'flex') {
                    slot.innerHTML = coinState.bonus_ready ? '<button class="coin-bonus-btn" onclick="claimDailyBonus()">Claim +5</button>' : '<span class="coin-cd-chip">⏳ ' + _fmtCd(coinState.bonus_cd) + '</span>';
                }
                if (changed) loadCoinPanel();
            }, 1000);
            function renderCoinModal() {
                document.getElementById('coinBalNum').innerText = coinState.coins || 0;
                document.getElementById('coinVipChip').innerText = coinState.vip ? '👑 VIP Member' : 'Free Member';
                const slot = document.getElementById('bonusSlot');
                slot.innerHTML = coinState.bonus_ready ? '<button class="coin-bonus-btn" onclick="claimDailyBonus()">Claim +5</button>' : '<span class="coin-cd-chip">⏳ ' + _fmtCd(coinState.bonus_cd) + '</span>';
                document.getElementById('referCountTxt').innerText = coinState.refer_count || 0;
                document.getElementById('refLinkInp').value = coinState.ref_link || '';
                renderAdcoinRow();  // 🆕 ১১শ রাউন্ড: বিজ্ঞাপন-দেখে-কয়েন রো (৫ কয়েন × ৩ বার → ১২ ঘণ্টা)
                // 🎯 ফ্রি-VIP প্রগ্রেস (মালিকের ৯ম রাউন্ড, স্ক্রিনশট-৪): প্রতি ৩ রেফার = ১ দিন ফ্রি VIP
                const _fp = coinState.refer_prog || 0, _ft = coinState.refer_count || 0;
                document.getElementById('freevipProg').innerText = _fp + '/3 ইনভাইট (মোট ' + _ft + ')';
                document.getElementById('freevipFill').style.width = (_fp / 3 * 100) + '%';
                document.getElementById('freevipSub').innerText = 'আর মাত্র ' + (3 - _fp) + ' জন বন্ধুকে রেফার করলেই অটোমেটিক ১ দিনের ফ্রি VIP পাবেন! (প্রতি ৩ রেফারে ১ দিন)';
                // 👑 Active-চিপ (মালিকের ৯ম রাউন্ড, স্ক্রিনশট-২): ইউজার যে প্ল্যান কিনেছে (vip_plan)
                // সেই প্ল্যানের বাটনের জায়গায় সবুজ "✅ Active" দেখাবে — দামের বাটন নয়
                document.getElementById('vipPlans').innerHTML = VIP_PLANS_JS.map(p => {
                    const _act = coinState.vip && coinState.vip_plan === p[0];
                    const _btn = _act ? '<span class="vip-active-chip">✅ Active</span>' : '<button class="vip-buy-btn" data-plan="' + p[0] + '" onclick="buyVipPlanBtn(this)">🪙 ' + p[2] + '</button>';
                    return '<div class="vip-row"><div><div class="vip-plan-name">👑 ' + p[1] + '</div><div class="vip-plan-sub">সব অ্যাড-গেট স্কিপ — ১০০% অ্যাড-ফ্রি</div></div>' + _btn + '</div>';
                }).join('');
            }
            // 🏷️ গ্লোবাল স্কোপেই থাকতে হবে — আগে ভুল করে renderCoinModal-এর ভিতরে বন্দি হয়ে গিয়েছিল,
            // তাই VIP-কেনার বাটনগুলো কাজ করছিল না (মালিকের ৮ম রাউন্ড স্ক্রিনশট-৪ ফিক্স)
            function buyVipPlanBtn(el) { buyVipPlan(el.getAttribute('data-plan')); }
            function openCoinModal() { document.getElementById('coinModal').style.display = 'flex'; renderCoinModalIfReady(); loadCoinPanel(); loadAdcoin(); }
            function renderCoinModalIfReady() { if (coinState && coinState.ok) renderCoinModal(); }
            async function claimDailyBonus() {
                try {
                    const res = await fetch('/api/coins/bonus', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ initData: INIT_DATA || '' }) });
                    const d = await res.json();
                    if (d.ok) { coinToast('🎁 +' + d.won + ' কয়েন যোগ হয়েছে!', true); loadCoinPanel(); }
                    else if (d.msg === 'cd') { coinToast('আজকের বোনাস নেওয়া হয়ে গেছে — ' + _fmtCd(d.cd) + ' পরে আবার!', false); }
                    else coinToast('একটু পরে চেষ্টা করুন!', false);
                } catch (e) { coinToast('নেটওয়ার্ক সমস্যা!', false); }
            }
            function openGiftModal() {
                if (coinState && coinState.ok && !coinState.gift_ready) { coinToast('⏳ পরবর্তী মিষ্টি বক্স: ' + _fmtCdLong(coinState.gift_cd), false); return; }
                document.getElementById('giftResult').style.display = 'none';
                document.getElementById('giftBackBtn').style.display = 'none';
                document.getElementById('giftBoxes').innerHTML = [0, 1, 2].map(i => '<div class="gift-box" onclick="pickGiftBox(' + i + ')"><div class="gbx-icn">🎁</div><div class="gbx-label">বক্স ' + (i + 1) + '</div></div>').join('');
                document.getElementById('giftModal').style.display = 'flex';
            }
            async function pickGiftBox(idx) {
                // 🎲 সার্ভারেই র‍্যান্ডম — ক্লায়েন্ট ঘুষি দিতে পারে না; রেস-প্রুফ ৭২-ঘণ্টা কুলডাউন
                try {
                    const res = await fetch('/api/giftbox/open', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ initData: INIT_DATA || '' }) });
                    const d = await res.json();
                    if (!d.ok) {
                        if (d.msg === 'cd') { coinToast('⏳ পরবর্তী মিষ্টি বক্স: ' + _fmtCdLong(d.cd), false); loadCoinPanel(); }
                        else coinToast('একটু পরে চেষ্টা করুন!', false);
                        return;
                    }
                    // রিভিল-ইফেক্ট: তিনটা বক্সেই ভ্যালু দেখা যায় — ইউজারের বাছাই (idx)-এ তার প্রাইজ, বাকি দুটো ডেকয়
                    document.getElementById('giftBoxes').innerHTML = [0, 1, 2].map(i => {
                        const val = (i === idx) ? d.won : d.decoys[i < idx ? i : i - 1];
                        return '<div class="gift-box opened' + (i === idx ? ' picked' : '') + '"><div class="gbx-icn">🎁</div><div class="gbx-val">+' + val + '</div>' + (i === idx ? '<div class="gbx-mine">আপনার!</div>' : '') + '</div>';
                    }).join('');
                    document.getElementById('giftResult').style.display = 'block';
                    document.getElementById('giftResult').innerHTML = '<div style="background: rgba(16,185,129,0.12); border: 1px solid rgba(16,185,129,0.5); border-radius: 12px; padding: 12px; font-size: 12.5px; font-weight: 800; color: #6EE7B7; text-align: center; line-height: 1.6;">🎉 অভিনন্দন! আপনি <b style="color:#FBBF24;">+' + d.won + ' কয়েন</b> পেয়েছেন!<br><span style="font-size: 10.5px; color: #94A3B8;">(পরবর্তী বক্স ৩ দিন পর)</span></div>';
                    document.getElementById('giftBackBtn').style.display = 'block';
                    loadCoinPanel();
                } catch (e) { coinToast('নেটওয়ার্ক সমস্যা!', false); }
            }
            function closeGiftBack() { closeModal('giftModal'); switchTab('home'); }  // 🏠 "দারুণ! ফিরে যান" → হোম
            async function buyVipPlan(plan) {
                try {
                    const res = await fetch('/api/vip/buy', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ initData: INIT_DATA || '', plan: plan }) });
                    const d = await res.json();
                    if (d.ok) { coinToast('👑 ' + d.days + ' দিনের VIP চালু — এখন ১০০% অ্যাড-ফ্রি!', true); loadCoinPanel(); fetchUserInfo(); }
                    else if (d.msg === 'coins') coinToast('কয়েন যথেষ্ট নেই — ডেইলি বোনাস + রেফার করে কয়েন জমান!', false);
                    else coinToast('একটু পরে চেষ্টা করুন!', false);
                } catch (e) { coinToast('নেটওয়ার্ক সমস্যা!', false); }
            }
            function copyRefLink() {
                const inp = document.getElementById('refLinkInp'); if (!inp || !inp.value) return;
                try { navigator.clipboard.writeText(inp.value).then(() => coinToast('✅ লিঙ্ক কপি হয়েছে — বন্ধুদের পাঠান!', true)).catch(() => { inp.select(); document.execCommand('copy'); coinToast('✅ লিঙ্ক কপি হয়েছে!', true); }); }
                catch (e) { inp.select(); document.execCommand('copy'); coinToast('✅ লিঙ্ক কপি হয়েছে!', true); }
            }
            /* 🎧 অ্যাডমিন কন্টাক্ট-মেনু: ৪টা অপশন — সব ক'টাই অ্যাডমিনের টেলিগ্রাম-ইউজারনেমে সরাসরি
               মেসেজ খোলে (openTgLink); ইউজারনেম সার্ভার-সেটিং (প্যানেল / বট /setcontact) থেকে আসে */
            let adminContactUser = '';
            async function openContactMenu() {
                const mEl = document.getElementById('contactModal'); mEl.style.display = 'flex';
                if (!adminContactUser) {
                    try { const r = await fetch('/api/contact'); const d = await r.json(); adminContactUser = ((d.username || '') + '').replace(/^@/, ''); } catch(e) {}
                }
                const u = adminContactUser || 'bdlatestmovie_bot';
                const opts = [
                    ['fa-solid fa-film', '🎬 মুভি রিকোয়েস্ট / জানতে চান'],
                    ['fa-solid fa-comments', '🙋 অ্যাডমিনের সাথে কথা বলুন'],
                    ['fa-solid fa-triangle-exclamation', '⚠️ মুভি / লিংকে সমস্যা রিপোর্ট'],
                    ['fa-solid fa-handshake', '🤝 বিজ্ঞাপন / অন্যান্য যোগাযোগ']
                ];
                document.getElementById('contactOptions').innerHTML = opts.map(function(o) {
                    return '<button class="contact-opt" onclick="openTgLink(\\'https://t.me/' + u + '\\')"><i class="' + o[0] + '"></i> ' + o[1] + '</button>';
                }).join('') + '<div class="contact-user">📨 সরাসরি মেসেজ পাঠান: @' + u + '</div>';
            }
            // 📢 টেলিগ্রাম-লিংক খোলা — মিনি-অ্যাপের ভিতরে tg.openTelegramLink, না হলে নিউ-ট্যাব
            function openTgLink(u) { try { if (tg && tg.openTelegramLink) { tg.openTelegramLink(u); return; } } catch(e) {} try { window.open(u, '_blank'); } catch(e) {} }

            /* 📋 পাবলিক রিকোয়েস্ট লিস্ট (ফ্রেন্ড-স্টাইল): কে কী চেয়েছে, একই মুভি কতবার চাওয়া হয়েছে,
               কবে চাওয়া হয়েছে — সবাই দেখতে পারে; নিচের বাটন থেকে নতুন রিকোয়েস্ট করা যায় */
            function openReqListModal() { document.getElementById('reqListModal').style.display = 'flex'; loadRequestList(); }
            async function loadRequestList() {
                const box = document.getElementById('reqListItems');
                if (!box) return;
                box.innerHTML = '<div style="text-align:center; color:#64748b; padding: 24px;">লোড হচ্ছে...</div>';
                try {
                    const res = await fetch('/api/requests');
                    const rows = await res.json();
                    if (!rows || !rows.length) { box.innerHTML = '<div style="text-align:center; color:#64748b; padding: 24px;">এখনো কোনো রিকোয়েস্ট নেই — প্রথম রিকোয়েস্টটা আপনিই করুন! 🎬</div>'; return; }
                    box.innerHTML = rows.map(function(r) {
                        const done = r.status === 'done';
                        // 🆕 মালিকের ১১শ রাউন্ড (স্ক্রিনশট-৮): ম্যাচড-মুভি থাকলে পোস্টার-থাম্বনেইল + ক্লিক করলেই
                        // বটে ?start=m_<id> → নতুন হলে অটো-স্টার্ট, পুরনো হলে সরাসরি মুভি-পোস্টার-কার্ড (যে কেউ করতে পারে)
                        // 🛠 ফিক্স (মালিকের রিপোর্ট: "সারফিরা-তে পোস্টার নাই"): /api/poster/ এন্ডপয়েন্ট আসলে নেই —
                        // সঠিক এন্ডপয়েন্ট /api/image/<photo_id>; এরজন্যই পোস্টার লুকিয়ে যাচ্ছিল। এখন ছোট পোস্টার দেখাবে,
                        // যে কোনো ইউজার পোস্টারে ক্লিক করেই মুভিটা খুলে দেখতে পারবে।
                        // 🆕 মালিকের নতুন নির্দেশ (স্ক্রিনশট-১): পোস্টার এখন **ল্যান্ডস্কেপ-মোডে** — সেম আপলোড করা
                        // পোস্টার, চওড়া কার্ডে; ইউজার আরামসে দেখে বুঝবে কোন মুভি, ক্লিক করেই খুলবে
                        const _ph = (r.photo_id && r.photo_id !== 'null') ? '<img src="/api/image/' + escHtml(r.photo_id) + '" onerror="this.style.display=&quot;none&quot;" style="width:92px; height:56px; border-radius:11px; object-fit:cover; object-position:center; background:#0b0b0f; flex-shrink:0; box-shadow:0 3px 10px rgba(0,0,0,.45);">' : '';
                        return '<div class="rq-item"' + (r.movie_id ? ' style="display:flex; gap:10px; align-items:center; cursor:pointer;" onclick="openReqMovie(\\'' + escHtml(r.movie_id) + '\\')"' : '') + '>' +
                            _ph +
                            '<div style="flex:1; min-width:0;">' +
                            '<div class="rq-title"><i class="fa-solid fa-clapperboard"></i>' + escHtml(r.title) + (r.year ? ' <span style="color:#94A3B8; font-size:11px; font-weight:700;">(' + escHtml(r.year) + ')</span>' : '') + '</div>' +
                            '<div class="rq-meta">👤 ' + escHtml(r.name || 'User') + ' • <b>' + (r.req_count || 1) + ' বার</b>' +
                            (timeAgo(r.created_at) ? ' • <span class="rq-ago">' + timeAgo(r.created_at) + '</span>' : '') + '</div>' +
                            (done ? '<div class="rq-done">✅ আপলোড হয়েছে</div>' : (r.movie_id ? '<div class="rq-pend" style="color:#4ADE80;">🟢 এখন দেখা যাচ্ছে — পোস্টারে ক্লিক করুন</div>' : '<div class="rq-pend">⏳ চাওয়া হয়েছে</div>')) +
                            '</div></div>';
                    }).join('');
                } catch(e) {
                    box.innerHTML = '<div style="text-align:center; color:#64748b; padding: 24px;">লোড করা যায়নি — একটু পরে আবার চেষ্টা করুন।</div>';
                }
            }
            // 🆕 ১১শ রাউন্ড: পেন্ডিং-লিস্টের পোস্টার-ক্লিক → বটে ?start=m_<id> — বট /start নিয়ে নতুনকে রেজিস্টার করে,
            // তারপর মুভি-পোস্টার-কার্ড; কার্ডের Watch Now → ৫ সেকেন্ডের Watch Now গেট → মুভি-পেজ (যে কেউ করতে পারে)
            function openReqMovie(mid) { closeModal('reqListModal'); openTgLink('https://t.me/' + BOT_USERNAME + '?start=m_' + mid); }
            // 🔍 রিকোয়েস্টের আগে অ্যাপে সার্চ — লেখা নাম দিয়ে সরাসরি সার্চ-ট্যাবে নিয়ে যায়
            function searchFromRequest() {
                const t = document.getElementById('reqTitle').value.trim();
                closeModal('reqModal');
                document.getElementById('searchInputMain').value = t;
                switchTab('search');
                if (t) searchMovies(1); else setTimeout(function(){ document.getElementById('searchInput').focus(); }, 350);
            }
            async function sendRequest() {
                const t = document.getElementById('reqTitle').value.trim();
                if (t.length < 2) { tg.showAlert('⚠️ মুভির নাম লিখুন!'); return; }
                if (!INIT_DATA) { tg.showAlert('⚠️ বটের Menu Button থেকে অ্যাপ খুলে রিকোয়েস্ট করুন।'); return; }
                const yr = document.getElementById('reqYear').value.trim();  // 📅 সাল অপশনাল — দিলে মুভি খুঁজে পাওয়া সহজ
                const body = JSON.stringify({ initData: INIT_DATA, title: t, year: yr });
                for (let attempt = 0; attempt < 2; attempt++) {  // 🛡 সার্ভার কোল্ড-স্টার্ট হলে ১ বার অটো-রিট্রাই
                    try {
                        const res = await fetch('/api/request/create', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: body });
                        if (!res.ok) { if (attempt === 0) { await new Promise(function(r){ setTimeout(r, 1200); }); continue; } tg.showAlert('⚠️ সার্ভার এখন ব্যস্ত — একটু পরে আবার চেষ্টা করুন।'); return; }
                        const d = await res.json();
                        if (d && d.ok) { closeModal('reqModal'); mbVibrate('success'); tg.showAlert('✅ রিকোয়েস্ট জমা হয়েছে! সরাসরি অ্যাডমিন প্যানেলে চলে গেছে — দ্রুত আপলোডের চেষ্টা করা হবে। 🎬'); }
                        else if (d && d.tg) tg.showAlert('⚠️ Telegram-এর ভিতর থেকে (বটের Menu Button) অ্যাপ খুলে রিকোয়েস্ট করুন।');
                        else tg.showAlert('⚠️ ' + ((d && d.msg) || 'পাঠানো যায়নি, আবার চেষ্টা করুন।'));
                        return;
                    } catch(e) { if (attempt === 0) { await new Promise(function(r){ setTimeout(r, 1200); }); continue; } tg.showAlert('⚠️ সংযোগ সমস্যা — ইন্টারনেট চেক করে আবার চেষ্টা করুন।'); return; }
                }
            }
            document.getElementById('searchInput').addEventListener('focus', function() { document.querySelector('.nav-item:nth-child(2)').click(); setTimeout(function() { document.getElementById('searchInputMain').focus(); }, 100); });
            

            // 🔗 ডিপ-লিংক: ব্রডকাস্ট/লগ পোস্টের Watch Now বাটনে ?open=<movie_id> বা ?startapp=<movie_id> থাকে —
            // 🎯 নতুন-পুরাতন সব ইউজারই প্রথমে "ফাইলটি প্রস্তুত!" মেসেজ দেখবে; Watch Now চাপলে
            // একবার অ্যাক্টিভ স্পন্সর লিংক খুলে (ইনকাম), ফিরে এসে আবার চাপলে সরাসরি ফাইলের পেজে যাবে।
            let gateMovie = null; let gateStep = 0; let gateGateId = null; let gateTimer = null; let gateWaitSec = 5;  // ⏱️ গেটের নিজের সেকেন্ড (সার্ভার থেকে আসে, ডাউনলোড গেটের ad_wait আলাদা)
            // 🧹 ডিপ-লিংক গেট রিসেট: চলমান গেট বাতিল + সব স্টেট শুরুর অবস্থায় (TRY AGAIN/আগে ফিরলে)
            function dlResetGate() {
                if (gateGateId) { try { fetch('/api/ad/abort', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({gateId: gateGateId, initData: INIT_DATA}), keepalive: true}).catch(function(){}); } catch(e) {} }
                gateGateId = null; gateStep = 0;
                clearGateLS();  // 🔧 রিকভারি-রেকর্ডও বাতিল
                adStartTime = 0; adAwayMs = 0; adAwayStart = null; adWasHidden = false;
                if (gateTimer) { clearInterval(gateTimer); gateTimer = null; }
                let btn = document.getElementById('gateWatchBtn');
                if (btn) { btn.disabled = false; btn.innerText = '🎬 Watch Now'; }
            }
            async function openFromDeepLink() {
                try {
                    // 🎯 ?open= + tgWebAppStartParam (startapp-ডিপ-লিংক; Desktop-এ initDataUnsafe.start_param খালি থাকে)
                    // দুটোই পড়া হয় যেন বটের সার্চ/শেয়ার/অ্যালার্ট-বাটনে ট্যাপ করলেই মিনি-অ্যাপ সরাসরি ওই মুভির পেজে খোলে
                    let _qs = new URLSearchParams(window.location.search);
                    let openId = _qs.get('open') || _qs.get('tgWebAppStartParam') || (tg.initDataUnsafe && tg.initDataUnsafe.start_param) || '';
                    // 📝 ?request=1 → সরাসরি মুভি-রিকোয়েস্ট মোডাল (বটের সতর্কবার্তার "মুভি রিকোয়েস্ট করুন" বাটন এটাই খোলে)
                    if (_qs.get('request') === '1') { try { openRequestModal(); } catch(e) {} }
                    if (!openId) return;
                    const res = await fetch('/api/movie/' + openId + '?uid=' + uid);
                    const data = await res.json();
                    if (data && data.movie) {
                        currentViewMovies = [data.movie];
                        showFileGate(data.movie);
                    }
                } catch(e) {}
            }
            
            function showFileGate(m) {
                gateMovie = m; gateStep = 0;
                if (gateTimer) { clearInterval(gateTimer); gateTimer = null; }
                gateGateId = null;
                let q = (m.files && m.files[0] && m.files[0].quality) ? ' [' + m.files[0].quality + ']' : '';
                document.getElementById('gateMovieTitle').innerText = (m.title || 'Movie') + q;
                document.getElementById('gateWatchBtn').innerText = '🎬 Watch Now';
                document.getElementById('gateWatchBtn').disabled = false;
                document.getElementById('fileGateModal').style.display = 'flex';
            }
            
            async function gateNextStep() {
                let btn = document.getElementById('gateWatchBtn');
                if (gateStep === 0) {
                    /* 🆕 ১৫শ রাউন্ড: হুবহু আগের (রিপো) ফ্লো — Watch Now চাপলেই সরাসরি অ্যাড-গেট; আগের
                       বাইপাস-সিস্টেম (টোস্ট + মোডাল খোলা) ফিরে এসেছে — সতর্ক-পেজ-স্টেপ বাদ */
                    // 🎯 টাইটেলে "18+" থাকলে অ্যাডাল্ট লিংক পুল, নাহলে নরমাল লিংক পুল
                    // 🛡️ লিংক + gate_id সার্ভার থেকে — এবং এখন wait সেকেন্ড সার্ভার-ভেরিফাইড:
                    // পুরো সময় অ্যাডে না থাকলে "ফাইলটি দেখুন" চাপলেও সার্ভার আটকে দেবে (আগে এখানে কোনো চেকই ছিল না!)
                    let isAdult = gateMovie && (gateMovie.is_adult || (gateMovie.title && gateMovie.title.toUpperCase().indexOf('18+') !== -1));
                    btn.disabled = true; btn.innerText = '⏳ প্রস্তুত হচ্ছে...';
                    try {
                        const fid = (gateMovie.files && gateMovie.files[0] && gateMovie.files[0].id) ? gateMovie.files[0].id : (gateMovie._id || '');
                        const res = await fetch('/api/ad/start', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({initData: INIT_DATA, movieId: String(fid || ''), adult: !!isAdult, flow: 'watch'})});
                        const g = await res.json();
                        if (!g.ok || !g.link) {
                            // লিংক পুল খালি → আটকে রাখব না, ফাইল পেজে পাঠিয়ে দিই
                            closeModal('fileGateModal');
                            if (gateMovie) { currentViewMovies = [gateMovie]; openDetail(0); }
                            return;
                        }
                        gateGateId = g.gate_id;
                        saveGateLS(g.gate_id, String(fid || ''), 'watch');  // 🔧 রিলোড-রিকভারি: gate_id + purpose সেভ
                        // ⏱️ Watch Now গেটের নিজের টাইমার (প্যানেলের "Watch Now গেট টাইম", ডিফল্ট ৫ সেকেন্ড) —
                        // ডাউনলোড গেটের adSettings.ad_wait আর কখনো ওভাররাইট হবে না (দুই টাইমার সম্পূর্ণ আলাদা)
                        gateWaitSec = (typeof g.wait === 'number' && g.wait > 0) ? g.wait : 5;
                        tg.openLink(g.link);
                        gateStep = 1;
                        // 🛡️ ডিপ-লিংক গেটেও বিকন ট্র্যাকিং চালু (visibility + blur) — সার্ভার আসল অ্যাড-টাইম পাবে
                        adStartTime = Date.now(); adAwayMs = 0; adAwayStart = null; adWasHidden = false;
                        let left = gateWaitSec;
                        btn.innerText = `⏳ অপেক্ষা করুন ${left}s`;
                        if (gateTimer) clearInterval(gateTimer);
                        const dlT0 = Date.now();
                        // ⏱️ ওয়াল-ক্লক কাউন্টডাউন — PC-তে এক্সটার্নাল ব্রাউজারে খুললেও বাটন আটকাবে না
                        gateTimer = setInterval(function() {
                            const rem = Math.max(0, Math.ceil((left * 1000 - (Date.now() - dlT0)) / 1000));
                            // 📡 মালিকের নতুন অটো-ফ্লো: ৫ সেকেন্ড পূর্ণ + ইউজার অ্যাড থেকে অ্যাপে ফিরে এলেই
                            // সরাসরি ফাইলের পেজ — "✅ ফাইলটি দেখুন" বাটন-চাপ আর লাগবে না।
                            if (rem <= 0 && adWasHidden && adAwayStart === null) { clearInterval(gateTimer); gateTimer = null; gateAutoVerify(); }
                            else if (rem > 0) { btn.innerText = `⏳ অপেক্ষা করুন ${rem}s`; }
                        }, 250);
                    } catch(e) { btn.disabled = false; btn.innerText = '🎬 Watch Now'; }
                } else {
                    // 🛡️ ফলব্যাক ম্যানুয়াল-ভেরিফাই (সাধারণত লাগে না — টিক-টাইমার/ফিরতেই gateAutoVerify নিজেই চলে)
                    gateAutoVerify();
                }
            }

            // 📡 Watch Now গেট অটো-ভেরিফাই (মালিকের নতুন ফ্লো): wait সেকেন্ড পূর্ণ + অ্যাপে ফিরতেই
            // সার্ভার-ভেরিফাই → সরাসরি ফাইলের পেজ খুলে যাবে — কোনো বাটন-চাপ লাগবে না।
            let gateAutoRunning = false;
            async function gateAutoVerify() {
                if (gateAutoRunning || !gateGateId) return;
                gateAutoRunning = true;
                let btn = document.getElementById('gateWatchBtn');
                try {
                    if (btn) { btn.disabled = true; btn.innerText = '🔍 যাচাই হচ্ছে...'; }
                    const vres = await fetch('/api/ad/verify', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({gateId: gateGateId, initData: INIT_DATA})});
                    const v = await vres.json();
                    if (v.ok && v.done) {
                        if (gateTimer) { clearInterval(gateTimer); gateTimer = null; }
                        gateGateId = null;
                        clearGateLS();  // 🔧 গেট শেষ — রিকভারি-রেকর্ড মুছে দাও
                        adStartTime = 0; adAwayMs = 0; adAwayStart = null; adWasHidden = false;
                        closeModal('fileGateModal');
                        // 🔧 ফিক্স: ডিপ-লিংকের গেট খোলার পর ব্যাকগ্রাউন্ডে হোম ফিড লোড হয়ে currentViewMovies
                        // ওভাররাইট হয়ে যায় — ফলে openDetail(0) সবসময় লেটেস্ট মুভি খুলে ফেলত!
                        // এখন গেটে যে মুভিটা দেখানো হয়েছিল (gateMovie) — সেটাই খুলবে
                        if (gateMovie) { currentViewMovies = [gateMovie]; openDetail(0); }
                    } else {
                        let rem = (v && typeof v.remain === 'number') ? v.remain : gateWaitSec;
                        // ⚠️ সময় বাকি ছিল — গেট রিসেট + 🆕 ১৫শ রাউন্ড: হুবহু আগের (রিপো) টোস্ট
                        dlResetGate();
                        tg.showAlert(`⚠️ পুরো ${gateWaitSec} সেকেন্ড অ্যাড পেজে থাকতে হবে! (${rem}s বাকি ছিল) — আবার Watch Now চেপে অ্যাড দেখুন।`);
                    }
                } catch(e) {
                    dlResetGate();
                    tg.showAlert('⚠️ যাচাই করা গেল না — আবার চেষ্টা করুন।');
                } finally { gateAutoRunning = false; }
            }
            
            // ⚙️ অ্যাড সেটিং লোড (ad_count / ad_wait / ব্যানার-টগল — অ্যাডমিন প্যানেলে বদলালে ৫ মিনিটে ধরা পড়ে)
            async function loadAdSettings() {
                try {
                    const res = await fetch('/api/settings/public');
                    const s = await res.json();
                    adSettings.ad_count = Math.max(1, s.ad_count || 1);
                    adSettings.ad_wait = Math.max(5, s.ad_wait || 10);
                    adSettings.active_link = s.active_link || '';
                    adSettings.active_adult_link = s.active_adult_link || '';
                    adSettings.series_per_page = Math.max(1, s.series_per_page || 10);  // 🎬 সিরিজ পেজিনেশন সেটিং (অ্যাডমিন সেট করেন)
                    adSettings.series_default_order = (s.series_default_order === 'new') ? 'new' : 'old';  // 🧭 ডাউনলোড লিস্টের ডিফল্ট ক্রম (অ্যাডমিন সেট করেন)
                    adSettings.combo_position = (s.combo_position === 'top') ? 'top' : 'bottom';  // 🎞 কম্বাইন্ড ফাইল সবার উপরে/নিচে (অ্যাডমিন সেট করেন)
                    adSettings.auto_flip_on_new = (s.auto_flip_on_new !== false);  // ⚡ নতুন EP-তে ২৪ ঘণ্টার অটো-উল্টানো (অ্যাডমিন চালু/বন্ধ করেন)
                    // 🚫 মালিকের ১২শ রাউন্ড: ব্যানার সম্পূর্ণ বাদ — টপ-অ্যাড-বার/ফিড-ব্যানার কখনোই দেখাবে না
                    AD_BANNERS_ON = false;
                    let bar = document.getElementById('topAdBar'); if (bar) bar.style.display = 'none';
                    document.querySelectorAll('.feed-ad-wrap').forEach(function(b) { b.innerHTML = ''; });
                } catch(e) {}
            }
            
            // বুটস্ট্র্যাপ অর্ডার: আগে ডিপ-লিংক চেক (is_new ঠিক করার জন্য), তারপর ইউজার রেজিস্ট্রেশন ও লিস্ট লোড
            (async function(){ updateTopAdBar(); applyCatMode(); await openFromDeepLink(); loadAdSettings(); recoverPendingGate(); recoverAdGatePend(); fetchUserInfo(); loadCoinPanel(); loadHomeMovies(1); loadFavorites(); loadTrending(); loadPinned(); loadMyAlerts(); loadUpcomingBanner(); loadHistory(); loadToday(); setInterval(loadAdSettings, 5*60*1000); })();
        </script>
    </body></html>'''
    
    html_code = html_code.replace("__DL_JSON__", dl_json)
    html_code = html_code.replace("__ADL_JSON__", adl_json)
    html_code = html_code.replace("__BOT_USERNAME__", BOT_USERNAME)
    # 🔒 সিকিউরিটি: আগে এখানে __BOT_TOKEN__-এ আসল বট-টোকেন পাবলিক HTML-এ বসে যেত
    # (যেকোনো ইউজার DevTools খুললেই টোকেন চুরি করতে পারত) — ক্লায়েন্ট-JS-এ টোকেনের কোনো ব্যবহারই নেই, তাই বাদ।
    html_code = html_code.replace("__BOT_USERNAME__", BOT_USERNAME)
    # 🚫 মালিকের ১২শ রাউন্ড: ব্যানার-অ্যাড সম্পূর্ণ বাদ — আর কোনো ব্যানার-JS ওয়েবসাইটে যায় না
    # (আগের __BANNERS_ON__/__BANNER_*__ রিপ্লেসগুলো বাদ; টোকেনগুলো HTML-তে আর নেই-ই)
    # 💰 ফিড ব্যানার কনফিগ (JS দিয়ে iframe বানাতে)
    html_code = html_code.replace("__AD300_CONF__", json.dumps(BANNER_300_CONF))
    html_code = html_code.replace("__AD320_CONF__", json.dumps(BANNER_320_CONF))
    html_code = html_code.replace("__ADULT_CONF__", json.dumps(BANNER_ADULT_CONF))
    html_code = html_code.replace("__AD320_ADULT_CONF__", json.dumps(BANNER_320_ADULT_CONF))
    # 💰 ব্যান্ডউইথ-সেভ (ETag): কনটেন্টের হ্যাশ আঙুল-ছাপ। ১০ মিনিট পরে অ্যাপ খুললেও ব্রাউজার
    # শুধু জিজ্ঞেস করে "আগেরটা এখনো ভ্যালিড?" — বদলানো না হলে সার্ভার ফাঁকা 304 দেয়
    # (১২২KB পেজের বদলে ~০.৩KB)। অ্যাডমিন সেটিংস/লিংক বদলালে হ্যাশ বদলায় → অটো নতুন পেজ।
    etag = '"' + hashlib.sha256(html_code.encode("utf-8")).hexdigest()[:32] + '"'
    _cc = "public, max-age=600, must-revalidate"
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers={"ETag": etag, "Cache-Control": _cc})
    return HTMLResponse(html_code, headers={"ETag": etag, "Cache-Control": _cc})

# ==========================================
# 10. Main Web App APIs
# ==========================================

# ✅ UptimeRobot এর জন্য Health Check Route
@app.get("/ping")
async def ping():
    return {"status": "ok"}

# ✅ প্রতি 14 মিনিটে নিজেকে পিং করার সিস্টেম (অ্যান্টি-স্লিপ)
# 🔧 ফিক্স: আগে ভুল করে bdviralbot-এর URL পিং হচ্ছিল — ফলে Movie Box নিজে ১৫ মিনিট পর ঘুমিয়ে যেত।
# এখন Render-এর RENDER_EXTERNAL_URL (না থাকলে APP_URL) দিয়ে নিজেরই /ping হিট হয়।
# খরচ: প্রতি পিং ~০.৩KB → মাসে ১০KB-এরও কম — ব্যান্ডউইথে চাপ নেই।
async def self_pinger():
    import asyncio
    while True:
        try:
            base = os.getenv("RENDER_EXTERNAL_URL") or APP_URL or ""
            if base:
                async with aiohttp.ClientSession() as session:
                    url = base.rstrip("/") + "/ping"
                    async with session.get(url) as resp:
                        print(f"Self-ping successful: {resp.status}")
        except Exception as e:
            print(f"Self-ping failed: {e}")
        # 14 মিনিট পর পর পিং করবে (Render 15 মিনিটে স্লিপ করে)
        await asyncio.sleep(14 * 60)
        
@app.get("/api/user/{uid}")
async def get_user_info(uid: int):
    user = await db.users.find_one({"user_id": uid})
    if not user:
        # ইউজার না থাকলে ডিফল্ট রিটার্ন
        return {"vip": False, "is_admin": False}
    
    # ভিআইপি চেক
    is_vip = user.get("vip_until", datetime.datetime.min) > datetime.datetime.utcnow()
    
    # অ্যাডমিন চেক (Owner ID এর সাথে মিলিয়ে)
    is_admin = (uid in admin_cache)
    
    return {
        "vip": is_vip,
        "is_admin": is_admin
    }

# ==========================================
# 💰 কয়েন-সিস্টেম API (মালিকের ৭ম রাউন্ড) — সব কল initData-HMAC যাচাই করা হয়,
# ভুয়া uid দিয়ে অন্যের কয়েন ক্লেইম/খরচ করা যাবে না; বোনাস/বক্স ক্লেইম অ্যাটমিক (রেস-প্রুফ)।
# ==========================================
class CoinsAuthModel(BaseModel):
    initData: str = ""
    plan: str = ""      # 👑 VIP-প্ল্যান (api/vip/buy): "1" / "3" / "7" / "30"

def _user_is_vip(user) -> bool:
    try:
        return user.get("vip_until", datetime.datetime.min) > datetime.datetime.utcnow()
    except Exception:
        return False

async def _gift_feed_items(limit: int = 8):
    """🎁 লাইভ-ফিড: সর্বশেষ বক্স-ওপেন (নাম + কয়েন) — মিনি-অ্যাপের হোম-টিকার এটা দেখায়"""
    rows = await db.gift_feed.find({}).sort("ts", -1).to_list(limit)
    return [{"name": r.get("name", "একজন ইউজার"), "coins": r.get("coins", 0),
             "ts": r.get("ts").isoformat() if r.get("ts") else ""} for r in rows]

@app.get("/api/coins")
async def api_coins(uid: int = 0, initData: str = ""):
    """💰 ব্যালেন্স + ডেইলি-বোনাস/বক্স কুলডাউন + রেফার-লিঙ্ক + লাইভ-ফিড একসাথে"""
    try:
        real_uid = await _gate_uid_guard(initData)
        if real_uid and real_uid != uid: uid = real_uid  # ভেরিফায়েড আইডিই চূড়ান্ত
        if uid <= 0: return {"ok": False}
        user = await db.users.find_one({"user_id": uid})
        if not user: user = {"coins": 0, "vip_until": datetime.datetime.min, "refer_count": 0}
        now = datetime.datetime.utcnow()
        bonus_cd = 0
        lb = user.get("last_bonus")
        if lb:
            bonus_cd = max(0, int((lb + datetime.timedelta(hours=DAILY_BONUS_CD_H) - now).total_seconds()))
        gift_cd = 0
        lg = user.get("last_gift")
        if lg:
            gift_cd = max(0, int((lg + datetime.timedelta(hours=GIFT_CD_H) - now).total_seconds()))
        vip_until = user.get("vip_until")
        # 👑 মালিকের ৯ম রাউন্ড (স্ক্রিনশট-২): কোন প্ল্যান কিনেছে সেটা ট্র্যাক করে UI-তে "Active" দেখানোর জন্য
        vip_plan = user.get("vip_plan", "")
        return {"ok": True, "coins": user.get("coins", 0),
                "vip": _user_is_vip(user),
                "vip_until": vip_until.isoformat() if vip_until else "",
                "vip_plan": vip_plan,
                "bonus_ready": bonus_cd == 0, "bonus_cd": bonus_cd,
                "gift_ready": gift_cd == 0, "gift_cd": gift_cd,
                "refer_count": user.get("refer_count", 0),
                "refer_prog": int(user.get("refer_count", 0) or 0) % 3,
                "ref_link": f"https://t.me/{BOT_USERNAME}?start=ref_{uid}",
                "feed": await _gift_feed_items()}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

@app.post("/api/coins/bonus")
async def api_coins_bonus(d: CoinsAuthModel):
    """🎁 ডেইলি বোনাস ক্লেইম: ২৪ ঘণ্টা পর পর +৫ কয়েন — অ্যাটমিক আপডেট (ডাবল-ক্লেইম অসম্ভব)"""
    try:
        uid = await _gate_uid_guard(d.initData)
        if uid == 0: return {"ok": False, "msg": "auth"}
        now = datetime.datetime.utcnow()
        cutoff = now - datetime.timedelta(hours=DAILY_BONUS_CD_H)
        res = await db.users.update_one(
            {"user_id": uid, "$or": [{"last_bonus": {"$exists": False}}, {"last_bonus": None}, {"last_bonus": {"$lte": cutoff}}]},
            {"$inc": {"coins": DAILY_BONUS_COINS}, "$set": {"last_bonus": now}})
        if res.modified_count == 1:
            u = await db.users.find_one({"user_id": uid})
            # 🛠 ম্যানেজমেন্ট-রেকর্ড (মালিকের নতুন ট্যাব): কে ডেইলি-চেক-ইন দিলো + কত পয়েন্ট
            await stat_event("daily_bonus", uid, coins=DAILY_BONUS_COINS)
            return {"ok": True, "won": DAILY_BONUS_COINS, "coins": u.get("coins", 0) if u else DAILY_BONUS_COINS}
        # কুলডাউন চলছে — বাকি সময় জানিয়ে দিই
        u = await db.users.find_one({"user_id": uid}) or {}
        lb = u.get("last_bonus")
        cd = max(0, int((lb + datetime.timedelta(hours=DAILY_BONUS_CD_H) - now).total_seconds())) if lb else DAILY_BONUS_CD_H * 3600
        return {"ok": False, "msg": "cd", "cd": cd}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

@app.post("/api/giftbox/open")
async def api_giftbox_open(d: CoinsAuthModel):
    """🎁 মিষ্টি-গিফট-বক্স: ৩ বক্স থেকে ১টা — ওয়েটেড র‍্যান্ডম প্রাইজ (৯২% ৫–২০ কয়েন, ২৫+ কদাচিৎ);
    ৩ দিন পর পর খোলা যাবে (মালিকের নির্দেশ); প্রতিটা ওপেন লাইভ-ফিডে যায় (সবাই নাম দেখবে)"""
    try:
        uid = await _gate_uid_guard(d.initData)
        if uid == 0: return {"ok": False, "msg": "auth"}
        u = await db.users.find_one({"user_id": uid})
        if not u:
            await db.users.insert_one({"user_id": uid, "coins": 0, "joined_at": datetime.datetime.utcnow(),
                                       "vip_until": datetime.datetime.min, "refer_count": 0})
            u = {"user_id": uid, "coins": 0}
        now = datetime.datetime.utcnow()
        cutoff = now - datetime.timedelta(hours=GIFT_CD_H)
        res = await db.users.update_one(
            {"user_id": uid, "$or": [{"last_gift": {"$exists": False}}, {"last_gift": None}, {"last_gift": {"$lte": cutoff}}]},
            {"$set": {"last_gift": now}})
        if res.modified_count != 1:
            lg = u.get("last_gift")
            cd = max(0, int((lg + datetime.timedelta(hours=GIFT_CD_H) - now).total_seconds())) if lg else GIFT_CD_H * 3600
            return {"ok": False, "msg": "cd", "cd": cd}
        # 🎲 ৩ বক্স: ইউজার যেটা বাছবে সেটাই তার প্রাইজ; বাকি ২টা ডেকয়-ভ্যালু (রিভিল-ইফেক্টের জন্য)
        won = _gift_roll()
        decoys = [_gift_roll(), _gift_roll()]
        # ইউজার যেন নিজের প্রাইজের সাথে পার্থক্য টের পায় — ডেকয়গুলো অন্তত দেখতে ভিন্ন না হলেও সমস্যা নেই
        u = await db.users.find_one({"user_id": uid})
        new_balance = u.get("coins", 0) + won
        await db.users.update_one({"user_id": uid}, {"$inc": {"coins": won}})
        name = (u.get("first_name") or "একজন ইউজার")[:20]
        await db.gift_feed.insert_one({"uid": uid, "name": name, "coins": won, "ts": now})
        # 🧹 ফিড ছোট রাখা — সর্বশেষ ৩০টার বাইরের রেকর্ড মুছে দিই
        try:
            feed_cnt = await db.gift_feed.count_documents({})
            if feed_cnt > GIFT_FEED_MAX:
                keep = await db.gift_feed.find({}).sort("ts", -1).skip(GIFT_FEED_MAX).to_list(1)
                if keep:
                    await db.gift_feed.delete_many({"ts": {"$lt": keep[0]["ts"]}})
        except: pass
        return {"ok": True, "won": won, "coins": new_balance, "decoys": decoys, "cd": GIFT_CD_H * 3600}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

@app.post("/api/vip/buy")
async def api_vip_buy(d: CoinsAuthModel):
    """👑 কয়েন দিয়ে VIP কেনা: ১দিন=৫০, ৩দিন=১৪০, ৭দিন=৩১০, ৩০দিন=১১০০ —
    VIP = ১০০% অ্যাড-ফ্রি (গেট-বাইপাস JS+সার্ভার দুই দিকেই আগেই আছে); অ্যাটমিক কয়েন-কাট"""
    try:
        uid = await _gate_uid_guard(d.initData)
        if uid == 0: return {"ok": False, "msg": "auth"}
        plan = str(d.plan or "")
        if plan not in VIP_PLANS: return {"ok": False, "msg": "plan"}
        days, price = VIP_PLANS[plan]
        u = await db.users.find_one({"user_id": uid})
        if not u: return {"ok": False, "msg": "nouser"}
        now = datetime.datetime.utcnow()
        base = u.get("vip_until") if u.get("vip_until") and u.get("vip_until") > now else now
        new_vip_until = base + datetime.timedelta(days=days)
        # 💳 অ্যাটমিক কাট: কয়েন যথেষ্ট না থাকলে আপডেট-ই হবে না (রেস-প্রুফ)
        # 👑 মালিকের ৯ম রাউন্ড: vip_plan-ও সেভ হয় — UI-তে ওই প্ল্যানের বাটনে "Active" দেখাবে
        res = await db.users.update_one({"user_id": uid, "coins": {"$gte": price}},
                                        {"$inc": {"coins": -price}, "$set": {"vip_until": new_vip_until, "vip_plan": plan}})
        if res.modified_count != 1: return {"ok": False, "msg": "coins"}
        u2 = await db.users.find_one({"user_id": uid})
        # 🛠 ম্যানেজমেন্ট-রেকর্ড (মালিকের নতুন ট্যাব): কে কোন VIP-প্ল্যান কিনলো + কত কয়েন খরচ
        await stat_event("vip_buy", uid, detail=f"👑 {days} দিনের VIP প্ল্যান", coins=price)
        return {"ok": True, "days": days, "coins": u2.get("coins", 0), "vip_until": new_vip_until.isoformat(), "vip_plan": plan}
    except Exception as e:
        return {"ok": False, "msg": str(e)}


# ✅ Pagination API Updated
# 🎬 সিরিজের এপিসোড ন্যাচারাল সর্ট (নতুন ফিচার): EP 1, EP 2, ... EP 10 — আগে টেক্সট-সর্টে "EP 10" আগে আসত
# শুধু দেখানোর সময় সাজানো হয়; DB/ফাইল-ডেলিভারি/ব্যান্ডউইথ সিস্টেমে কোনো প্রভাব নেই
def _episode_sort_key(f):
    q = str(f.get("quality", ""))
    nums = re.findall(r"\d+", q)
    return (int(nums[0]) if nums else 10**9, q)

def sort_series_files(files):
    try:
        return sorted(files, key=_episode_sort_key)
    except Exception:
        return files

# 🏷️ সিরিজ ট্যাগ (NEW/END): টাইটেল-ভিত্তিক ট্যাগ মুভি-লিস্ট রেসপন্সের সাথেই এমবেড হয় —
# ইউজারের ব্রাউজার থেকে অতিরিক্ত কোনো রিকোয়েস্ট লাগে না (ব্যান্ডউইথ-জিরো সিস্টেম অক্ষত)
def _auto_new_first(new_ep_at):
    """🎞 নতুন এপিসোড যোগ হওয়ার ২৪ ঘণ্টার মধ্যে থাকলে True — ওয়েব অ্যাপ ওই সিরিজের ডাউনলোড-লিস্ট
    অটোমেটিক 'নতুন আগে' (Newest first) ক্রমে দেখাবে (মালিকের নির্দেশ: "৬ নাম্বার এপিসোড শেয়ার করলে
    উল্টানো হয়ে যাবে — একদিনের জন্য"), ২৪ ঘণ্টা পর নিজে থেকেই অ্যাডমিন-সেট ডিফল্ট ক্রমে ফিরে যায়।"""
    try:
        if not isinstance(new_ep_at, datetime.datetime): return False
        return (datetime.datetime.utcnow() - new_ep_at) < datetime.timedelta(hours=24)
    except Exception:
        return False

async def _mark_new_ep_if_existing(title):
    """🎞 নতুন EP আগের সিরিজে (একই টাইটেল DB-তে আগে থেকেই আছে) যোগ হলে ওই টাইটেলের সব ডকে
    new_ep_at বসায় — এর ভিত্তিতে ওয়েব অ্যাপ ২৪ ঘণ্টার জন্য 'নতুন আগে' ক্রম দেখায়। নতুন পোস্টে
    (টাইটেল আগে নেই) কিছু করার দরকার নেই — সে EP 1 থেকেই দেখাবে।"""
    try:
        t = (title or "").strip()
        if not t: return
        if await db.movies.count_documents({"title": t}, limit=1) == 0: return
        await db.movies.update_many({"title": t}, {"$set": {"new_ep_at": datetime.datetime.utcnow()}})
    except Exception as e:
        print(f"⚠️ new_ep_at mark error: {e}")

async def attach_series_tags(movies):
    try:
        titles = []
        for m in movies:
            t = m.get("title") or m.get("_id")
            if t and t not in titles: titles.append(t)
        if not titles: return
        tag_map = {}
        async for t in db.series_tags.find({"title": {"$in": titles}}):
            tag_map[t["title"]] = t.get("tag", "")
        for m in movies:
            t = m.get("title") or m.get("_id")
            m["tag"] = tag_map.get(t, "")
    except Exception:
        pass

@app.get("/api/list")
async def list_movies(page: int = 1, q: str = "", uid: int = 0, cat: str = "Home"):
    if uid in banned_cache: return {"movies": [], "total_pages": 0}
    # 📄 মালিকের নির্দেশ: হোম পেজে কম কমে ৪০টা মুভি দেখাবে — তারপর Page 2-তে যাবে (আগে ২০ ছিল)
    limit = 40
    unlocked_ids = []
    _list_vip = False
    if uid != 0:
        time_limit = datetime.datetime.utcnow() - datetime.timedelta(hours=24)
        async for u in db.user_unlocks.find({"user_id": uid, "unlocked_at": {"$gt": time_limit}}): unlocked_ids.append(u["movie_id"])
        # 🔓 ২৪-ঘণ্টা নিয়ম + 👑 VIP: পোস্টার-লিস্টেও আসল আনলক-অবস্থা যাবে
        _udoc = await db.users.find_one({"user_id": uid}, {"unlocked_files": 1, "unlocked_movies": 1, "unlocked_files_at": 1, "unlocked_movies_at": 1, "vip_until": 1}) or {}
        _af, _am = _active_unlocks(_udoc)
        unlocked_ids += list(_af) + list(_am)
        _list_vip = bool(_udoc.get("vip_until") and _udoc.get("vip_until") > datetime.datetime.utcnow())
    match_stage = {}
    if q: match_stage["title"] = {"$regex": q, "$options": "i"}
    if cat == "Adult Content":
        # 🔞 অ্যাডাল্ট ক্যাটাগরি — শুধু অ্যাডাল্ট মুভিই (এজ-ভেরিফাই গেটের পরে এখানে আসা যায়)
        match_stage = {"$or": ADULT_MATCH_OR}
    else:
        if q: match_stage["title"] = {"$regex": q, "$options": "i"}
        # 🆕 "English" পিলে Hollywood-ট্যাগ করা পুরনো মুভিও দেখাবে (ক্যাটাগরির নাম Hollywood → English হয়েছে)
        if cat and cat != "Home": match_stage["categories"] = {"$in": ["English", "Hollywood"]} if cat == "English" else {"$in": [cat]}
        # 🔞 অ্যাডাল্ট মুভি আবার হোম/ক্যাটাগরি/সার্চ ফিডেই থাকবে (মালিকের নতুন নির্দেশ) —
        #    তবে ১৮+ ভেরিফাই না-করা ইউজারের কাছে কার্ড ব্লার + "18+" ব্যাজ দেখাবে (কার্ডে ক্লিক করলেই বয়স-মোডাল),
        #    ভেরিফাই করা ইউজার (Yes চেপেছে) সবকিছু স্বাভাবিকভাবেই দেখতে পাবে। ব্লার-লজিক মিনি-অ্যাপের কার্ডে।
    
    total_unique_titles = len(await db.movies.distinct("title", match_stage))
    total_pages = math.ceil(total_unique_titles / limit)
    
    pipeline = [
        {"$match": match_stage}, {"$sort": {"created_at": -1}},  # 🛠 নতুন-ডক-আগে: $first সর্বশেষ আপলোডের পুরো ক্যাটাগরি নেয় (নইলে পুরনো ডকের ১-ক্যাটাগরি দেখায়)
        {"$group": {"_id": "$title", "photo_id": {"$first": "$photo_id"}, "clicks": {"$sum": "$clicks"}, "views": {"$sum": "$views"}, "created_at": {"$max": "$created_at"}, "year": {"$first": "$year"}, "categories": {"$first": "$categories"}, "new_ep_at": {"$max": "$new_ep_at"}, "files": {"$push": {"id": {"$toString": "$_id"}, "quality": {"$ifNull": ["$quality", "Main"]}}}}},
        {"$sort": {"created_at": -1}}, {"$skip": (page - 1) * limit}, {"$limit": limit},
        {"$addFields": {"title": "$_id"}}  # <--- এই লাইনটি যোগ করা হয়েছে
    ]
    movies = await db.movies.aggregate(pipeline).to_list(limit)
    for m in movies:
        m["is_adult"] = is_adult_movie(m)
        m["files"] = sort_series_files(m["files"])  # 🎬 এপিসোড ন্যাচারাল সর্ট (EP 1,2,...10) — শুধু দেখানোর ক্রম
        m["auto_new_first"] = _auto_new_first(m.pop("new_ep_at", None))  # 🎞 নতুন EP-তে ২৪ ঘণ্টার অটো-উল্টানো ফ্ল্যাগ
        # নিচের লাইনে movie_id কনভার্সন করা হয়েছে, এটি ঠিক আছে কিন্তু চেক করে দেখুন
        for f in m["files"]:
            # ফাইল আনলক চেক (👑 VIP = সব আনলকড; 🔓 ২৪-ঘণ্টা নিয়ম)
            f["is_unlocked"] = True if _list_vip else (f["id"] in unlocked_ids)
    await attach_series_tags(movies)  # 🏷️ NEW/END ট্যাগ রেসপন্সেই এমবেড (অতিরিক্ত রিকোয়েস্ট নেই)
    return {"movies": movies, "total_pages": total_pages}

@app.get("/api/random")
async def get_random_movie():
    try:
        # ডাটাবেস থেকে র‍্যান্ডমলি ১টি মুভি আনা
        movie = await db.movies.aggregate([{"$match": {"$nor": ADULT_MATCH_OR}}, {"$sample": {"size": 1}}]).to_list(1)
        if movie:
            m = movie[0]
            m["_id"] = str(m["_id"]) # ObjectId কে স্ট্রিং-এ কনভার্ট করা
            await attach_series_tags([m])  # 🏷️ NEW/END ট্যাগ এমবেড
            return {"movie": m}
        return {"movie": None}
    except Exception as e:
        return {"movie": None}

# ✅ ডিপ-লিংক API: একটি নির্দিষ্ট মুভি (একই টাইটেলের সব ফাইলসহ) ওয়েব অ্যাপে সরাসরি খোলার জন্য
# is_new = ইউজার আগে কোনো ফাইল আনলক/ডাউনলোড করেনি → তাদের জন্য ওয়েব অ্যাপে Watch Now গেট দেখানো হয়
@app.get("/api/movie/{movie_id}")
async def get_single_movie(movie_id: str, uid: int = 0):
    try:
        unlocked_ids = []
        is_new = False
        _single_vip = False
        if uid != 0:
            time_limit = datetime.datetime.utcnow() - datetime.timedelta(hours=24)
            async for u in db.user_unlocks.find({"user_id": uid, "unlocked_at": {"$gt": time_limit}}):
                unlocked_ids.append(u["movie_id"])
            is_new = (await db.user_unlocks.find_one({"user_id": uid}) is None)
            # 🔓 ২৪-ঘণ্টা নিয়ম + 👑 VIP: এই ফাইলগুলো ডাউনলোড-লিস্টে আনলকড (🔓) দেখাবে
            _udoc = await db.users.find_one({"user_id": uid}, {"unlocked_files": 1, "unlocked_movies": 1, "unlocked_files_at": 1, "unlocked_movies_at": 1, "vip_until": 1}) or {}
            _af, _am = _active_unlocks(_udoc)
            unlocked_ids += list(_af) + list(_am)
            _single_vip = bool(_udoc.get("vip_until") and _udoc.get("vip_until") > datetime.datetime.utcnow())
        movie = await db.movies.find_one({"_id": ObjectId(movie_id)})
        if not movie: return {"movie": None, "is_new": False}
        # একই টাইটেলের সব ফাইল একত্র করা (লিস্ট API-এর গ্রুপ ফরম্যাটেই)
        pipeline = [
            {"$match": {"title": movie["title"]}}, {"$sort": {"created_at": -1}},
            {"$group": {"_id": "$title", "photo_id": {"$first": "$photo_id"}, "clicks": {"$sum": "$clicks"}, "views": {"$sum": "$views"}, "created_at": {"$max": "$created_at"}, "year": {"$first": "$year"}, "categories": {"$first": "$categories"}, "new_ep_at": {"$max": "$new_ep_at"}, "files": {"$push": {"id": {"$toString": "$_id"}, "quality": {"$ifNull": ["$quality", "Main"]}}}}}
        ]
        movies = await db.movies.aggregate(pipeline).to_list(1)
        if not movies: return {"movie": None}
        m = movies[0]; m["title"] = m["_id"]; m["is_adult"] = is_adult_movie(m)
        m["files"] = sort_series_files(m["files"])  # 🎬 এপিসোড ন্যাচারাল সর্ট (ডিপ-লিংকেও ঠিক ক্রম)
        m["auto_new_first"] = _auto_new_first(m.pop("new_ep_at", None))  # 🎞 নতুন EP-তে ২৪ ঘণ্টার অটো-উল্টানো ফ্ল্যাগ
        for f in m["files"]: f["is_unlocked"] = True if _single_vip else (f["id"] in unlocked_ids)
        await attach_series_tags([m])  # 🏷️ NEW/END ট্যাগ এমবেড
        return {"movie": m, "is_new": is_new}
    except Exception as e:
        return {"movie": None, "is_new": False}

# ✅ পাবলিক সেটিংস: ওয়েব অ্যাপ কতগুলো অ্যাড (ad_count) ও কত সেকেন্ড (ad_wait) দেখাবে সেটা জানার জন্য
@app.get("/api/settings/public")
async def get_public_settings():
    try:
        aw, ac = await gate_get_settings()
        dl_cfg = await db.settings.find_one({"id": "direct_links"}); links = dl_cfg.get("links", []) if dl_cfg else []
        adl_cfg = await db.settings.find_one({"id": "adult_direct_links"}); alinks = adl_cfg.get("links", []) if adl_cfg else []
        banners = bool(await get_setting("banners_enabled", False))
        # 🎲 র‍্যান্ডম সিস্টেম: গেট-লিংক এখন /api/ad/start সার্ভার-সাইডেই দেয়; এখানে শুধু পুল খালি কি না জানা যথেষ্ট
        # 🎬 সিরিজ পেজিনেশন: ডাউনলোড পপ-আপে প্রতি পেজে কতগুলো এপিসোড দেখাবে (অ্যাডমিন সেট করেন, ডিফল্ট ১০)
        sp = await get_setting("series_per_page", 10)
        try: sp = max(1, min(50, int(sp)))
        except: sp = 10
        # 🧭 ডিসপ্লে সেটিংস (নতুন): ডাউনলোড লিস্টের ডিফল্ট ক্রম + কম্বাইন্ড-ফাইলের অবস্থান + নতুন-EP অটো-উল্টানো
        def_order = await get_setting("series_default_order", "old")
        def_order = "new" if str(def_order).lower() == "new" else "old"
        combo_pos = await get_setting("combo_position", "bottom")
        combo_pos = "top" if str(combo_pos).lower() == "top" else "bottom"
        auto_flip = await get_setting("auto_flip_on_new", True)
        auto_flip = False if str(auto_flip).lower() in ("false", "0", "off", "no") else bool(auto_flip)
        return {"ad_count": ac, "ad_wait": aw, "banners": banners,
                "series_per_page": sp,
                "series_default_order": def_order, "combo_position": combo_pos, "auto_flip_on_new": auto_flip,
                "active_link": (links[0] if links else ""), "active_adult_link": (alinks[0] if alinks else ""),
                "has_normal": bool(links), "has_adult": bool(alinks)}
    except:
        return {"ad_count": 1, "ad_wait": 10, "banners": False, "series_per_page": 10, "series_default_order": "old", "combo_position": "bottom", "auto_flip_on_new": True, "active_link": "", "active_adult_link": "", "has_normal": False, "has_adult": False}

# 🖼️ প্লেসহোল্ডার-পোস্টার (সার্ভার নিজেই সার্ভ করে — বাইরের সার্ভিস মরলেও পোস্টার আর কখনো ভাঙবে না;
# আগে একটা বাইরের প্লেসহোল্ডার-সার্ভিসে রিডাইরেক্ট হতো — সেটা মরে যাওয়ায় কিছু পোস্টার ব্রোকেন দেখাত)
PLACEHOLDER_POSTER_SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="600" viewBox="0 0 400 600"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#1e293b"/><stop offset="1" stop-color="#0f172a"/></linearGradient></defs><rect width="400" height="600" fill="url(#g)"/><circle cx="200" cy="235" r="80" fill="#ef4444"/><text x="200" y="265" font-size="88" text-anchor="middle">🎬</text><text x="200" y="388" font-size="36" font-weight="bold" text-anchor="middle" fill="#f8fafc" font-family="Arial">Movie Box</text><text x="200" y="435" font-size="24" text-anchor="middle" fill="#94a3b8" font-family="sans-serif">পোস্টার শীঘ্রই আসছে</text></svg>'
PLACEHOLDER_18PLUS_SVG = '<svg xmlns="http://www.w3.org/2000/svg" width="400" height="600" viewBox="0 0 400 600"><defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#7f1d1d"/><stop offset="1" stop-color="#1c1917"/></linearGradient></defs><rect width="400" height="600" fill="url(#g)"/><circle cx="200" cy="250" r="86" fill="#450a0a" stroke="#ef4444" stroke-width="6"/><text x="200" y="278" font-size="80" font-weight="bold" text-anchor="middle" fill="#ef4444" font-family="Arial">18+</text><text x="200" y="400" font-size="26" text-anchor="middle" fill="#fca5a5" font-family="sans-serif">🔞 ১৮+ কনটেন্ট — নিশ্চিত করুন</text></svg>'

def _svg_response(svg: str) -> Response:
    return Response(content=svg, media_type="image/svg+xml", headers={"Cache-Control": "public, max-age=86400"})

# 💰 পোস্টার-ক্যাশ ফোল্ডার (Render-এ /tmp-তে লেখা যায়; রিস্টার্টে মুছে গেলেও আবার বসে যায়)
# ==========================================
# 💰💰 ব্যান্ডউইথ-জিরো পোস্টার সিস্টেম (মালিকের নির্দেশ: "১ বছর চালালেও ১GB-ও খরচ হবে না")
# আগে: পোস্টার ছবি প্রতিবার রেন্ডার সার্ভার দিয়ে স্ট্রিম হতো — নতুন ইউজার/ক্যাশ-মিস মানেই
# প্রতিটি পোস্টারের বাইট রেন্ডারের ৫GB ব্যান্ডউইথ খেয়ে ফেলত।
# এখন: রেন্ডার থেকে যায় শুধু ~৩০০ বাইটের একটা 302 রিডাইরেক্ট — ছবির বাইট ব্রাউজার
# সরাসরি টেলিগ্রামের নিজের সার্ভার (api.telegram.org) থেকে নেয়। রেন্ডারের ব্যান্ডউইথ = জিরো।
# ==========================================
@app.get("/api/image/{photo_id}")
async def get_image(photo_id: str, r: int = 0):
    # r=1 → ক্যাশ-রিফ্রেশ: JS onerror রিট্রাই করলে নতুন getFile হয় (টেলিগ্রাম লিংক সাধারণত
    # অনেকদিন বাঁচে; ১ ঘণ্টার গ্যারান্টির পরেও মরলে এই রিট্রাই-ই যত্ন নেয়)
    try:
        if not photo_id or photo_id in ("null", "undefined", "None", "none"):
            return _svg_response(PLACEHOLDER_POSTER_SVG)
        now = datetime.datetime.utcnow()
        cache = await db.file_cache.find_one({"photo_id": photo_id})
        if r == 1 or not cache or cache.get("expires_at", now) <= now:
            file_info = await bot.get_file(photo_id)
            file_path = file_info.file_path
            if not file_path:
                return _svg_response(PLACEHOLDER_POSTER_SVG)
            await db.file_cache.update_one(
                {"photo_id": photo_id},
                {"$set": {"file_path": file_path, "expires_at": now + datetime.timedelta(hours=1)}},
                upsert=True,
            )
        else:
            file_path = cache["file_path"]
        # ছবি নয় (ভিডিও/ডকুমেন্ট/অডিও থাম্বনেইল) → প্লেসহোল্ডার; টোকেন-URL কোথাও যায় না
        prefix = (file_path or "").split("/", 1)[0].lower()
        if prefix in ("videos", "documents", "audios", "animations", "stickers", "video_notes"):
            return _svg_response(PLACEHOLDER_POSTER_SVG)
        # 💰 ম্যাজিক লাইন: ছবির বাইট রেন্ডার দিয়ে যায় না — ব্রাউজার নিজেই টেলিগ্রাম CDN থেকে নেয়।
        # 302 (স্থায়ী নয়) + ৬ ঘণ্টার ব্রাউজার-ক্যাশ → একই পোস্টারের রিকোয়েস্ট দিনে ৪-এর মতো।
        # টেলিগ্রাম লিংক মরে গেলে (বিরল) JS onerror নিজেই ?r=1 দিয়ে ফ্রেশ লিংক নেয়।
        return RedirectResponse(
            f"https://api.telegram.org/file/bot{TOKEN}/{file_path}",
            status_code=302,
            headers={"Cache-Control": "public, max-age=21600"},
        )
    except Exception:
        return _svg_response(PLACEHOLDER_POSTER_SVG)

@app.get("/api/poster.svg")
async def poster_fallback_svg():
    # JS ইমেজ-ফেইল ফলব্যাক — ইনলাইন SVG স্ট্রিং, প্রায় জিরো ব্যান্ডউইথ
    return _svg_response(PLACEHOLDER_POSTER_SVG)

@app.get("/api/plus18.svg")
async def plus18_svg():
    return _svg_response(PLACEHOLDER_18PLUS_SVG)

# ==========================================
# 10.2 🛡️ সার্ভার-সাইড অ্যাড গেট সিস্টেম (Sector Gate — অ্যাপের v5.3 সিস্টেমের বট-ভার্সন)
# ==========================================
# ❌ আগের সমস্যা: পুরো গেট ছিল শুধু ক্লায়েন্ট-সাইড JS। সার্ভার (/api/send) কখনো চেকই করত না
#    ইউজার সত্যিই অ্যাড দেখেছে কি না — তাই PC/DevTools (কনসোলে এক লাইনের fetch) দিয়ে যেকোনো
#    ডিভাইস থেকে অ্যাড না দেখেই ফাইল নেওয়া যেত → ইম্প্রেশন হারাত, ইনকাম পড়ে যেত।
# ✅ এখন: প্রতিটি গেট সার্ভারে রেকর্ড হয় — লিংক সার্ভারই র‍্যান্ডম বেছে দেয় (no-repeat),
#    আসল সময় (away-time) সার্ভারে জমা হয় (beacon), verify-এ সার্ভারই সিদ্ধান্ত নেয়,
#    আর /api/send ভেরিফাইড গেট ছাড়া ফাইল দেয় না। VIP গেট-ফ্রি।
# ফ্লো: /api/ad/start (লিংক+gate_id) → ইউজার অ্যাডে যায় → beacon(away/back) → /api/ad/verify
#      → সব রাউন্ড শেষে /api/send (ভেরিফাইড গেট গুনে দেখে)

class GateStartModel(BaseModel):
    initData: str; movieId: str; adult: bool = False
    flow: str = "download"  # 'download' = ডাউনলোড গেট (ad_wait) | 'watch' = Watch Now গেট (watch_wait, ডিফল্ট ৫)
    pool: str = ""  # 🆕 ১২শ রাউন্ড: 'monetag' = মনিটেক ডাইরেক্ট লিঙ্ক-পুল (রোটেশন), খালি = নরমাল/অ্যাডাল্ট পুল

class GateBeatModel(BaseModel):
    gateId: str; initData: str; phase: str  # 'away' | 'back'

class GateVerifyModel(BaseModel):
    gateId: str; initData: str

def gate_settings():
    """⚙️ গেট সেটিংস (অ্যাডমিন প্যানেল/কমান্ড থেকে বদলানো যায়): অপেক্ষা-সেকেন্ড, রাউন্ড
    (TTL বাদ — ইউজার-ফ্রেন্ডলি: ১০ সেকেন্ড পার করলেই গেট ভেরিফাইড, আর কোনো এক্সপায়ার নেই)"""
    async def _inner():
        aw = await get_setting("ad_wait", 10)
        ac = await get_setting("ad_count", 1)
        try: aw = max(5, min(120, int(aw or 10)))
        except Exception: aw = 10
        try: ac = max(1, min(5, int(ac or 1)))
        except Exception: ac = 1
        return aw, ac
    return _inner

async def gate_get_settings():
    return await gate_settings()()

async def watch_wait_get() -> int:
    """⏱️ Watch Now গেটের আলাদা অপেক্ষা-সেকেন্ড (ডিফল্ট ৫) — ডাউনলোড গেটের ad_wait থেকে
    সম্পূর্ণ আলাদা। মালিকের নির্দেশ: লগ-চ্যানেল/ব্রডকাস্টের Watch Now গেট ৫ সেকেন্ড, ডাউনলোড গেট
    আগের মতোই ১০ সেকেন্ড — দুটোই প্যানেল/কমান্ড থেকে আলাদাভাবে বদলানো যাবে।"""
    try: ww = await get_setting("watch_wait", 5)
    except Exception: ww = 5
    try: ww = max(5, min(120, int(ww or 5)))
    except Exception: ww = 5
    return ww

async def pick_link_for_user(uid: int, adult: bool):
    """🎲 সার্ভার-সাইড র‍্যান্ডম লিংক পিক — অ্যাপের directLinkNow-এর মতো: পুল থেকে র‍্যান্ডম,
    কিন্তু এই ইউজারের সর্বশেষ সার্ভ করা লিংকটা পরপর দুইবার যাবে না। রিটার্ন: (লিংক, পুল-সাইজ)"""
    key = "adult_direct_links" if adult else "direct_links"
    cfg = await db.settings.find_one({"id": key})
    links = (cfg or {}).get("links", []) or []
    if not links: return None, 0
    last = None
    try:
        prev = await db.ad_gates.find_one({"uid": uid, "adult": adult, "link": {"$exists": True}},
                                          sort=[("started_at", -1)])
        if prev: last = prev.get("link")
    except Exception:
        pass
    pool = [u for u in links if u != last] or list(links)
    return random.choice(pool), len(links)

async def _gate_uid_guard(init_data: str):
    """🪪 initData যাচাই — আসল টেলিগ্রাম ইউজার আইডি বের করে দেয়; ভুয়া হলে 0"""
    if not validate_tg_data(init_data): return 0
    uid, _name = tg_user_from_init(init_data)
    return uid or 0

# 🚫 মালিকের নতুন নির্দেশ: টাইমার শেষে বটের "🔔 সময় শেষ!" মেসেজ-নোটিফিকেশন সম্পূর্ণ বাদ।
# নতুন অটো-সেন্ড ফ্লোতে ইউজার অ্যাড থেকে অ্যাপে ফিরতেই "Sending File..." দেখিয়ে ফাইল অটোমেটিক চলে যায় —
# আলাদা কোনো "সময় শেষ" লেখা/ঝাঁকুনির দরকারই নেই। (আগের gate_timer_buzz সিস্টেম পুরোপুরি সরানো হয়েছে)

@app.post("/api/ad/start")
async def ad_gate_start(d: GateStartModel):
    """🎬 গেট শুরু: সার্ভার র‍্যান্ডম লিংক ঠিক করে gate_id দেয় — ক্লায়েন্ট শুধু খুলবে,
    লিংক বদলানো/টাইমার চালানোর সুযোগ নেই। রিটার্ন: {gate_id, link, wait, count, pool}"""
    try:
        uid = await _gate_uid_guard(d.initData)
        if uid == 0 or uid in banned_cache: return {"ok": False, "msg": "auth"}
        # 🚦 রেট-লিমিট: ঘণ্টায় সর্বোচ্চ ৬০টা গেট শুরু (স্প্যাম/ফার্মিং আটকাতে)
        hour_ago = datetime.datetime.utcnow() - datetime.timedelta(hours=1)
        started_cnt = await db.ad_gates.count_documents({"uid": uid, "started_at": {"$gte": hour_ago}})
        if started_cnt >= 120: return {"ok": False, "msg": "rate"}  # 🆕 ১৭শ রাউন্ড: ৬০→১২০ (লোডিং-আটকে-কম্প্লেইন ফিক্স)
        aw, ac = await gate_get_settings()
        # ⏱️ দুই গেটের আলাদা টাইমার: Watch Now গেট (flow=watch) → watch_wait (ডিফল্ট ৫),
        # ডাউনলোড গেট → ad_wait (আগের মতোই ১০)। গেট-ডকুমেন্টেই wait সেভ হয় — পরে সেটিং বদলালেও
        # চলমান গেটের যাচাই ভাঙবে না।
        wait_used = await watch_wait_get() if d.flow == "watch" else aw
        # 🎲 ১২শ রাউন্ড: pool='monetag' → মনিটেকের নিজের ডাইরেক্ট লিঙ্ক-পুল থেকে র‍্যান্ডম (রোটেশন);
        # 🆕 ১৬শ রাউন্ড (মালিকের নির্দেশ): pool খালি (সাধারণ গেট) হলেও **মনিটেক + নরমাল মিক্স র‍্যান্ডম
        # রোটেশন** — দুই পুলের লিঙ্কই ঘুরিয়ে ঘুরিয়ে যাবে (ইনকাম দুই দিক থেকেই);
        # মনিটেক পুল খালি হলে নরমাল পুলে ফলব্যাক। অ্যাডাল্ট → সবসময় অ্যাডাল্ট পুল (মনিটেক অ্যাডাল্ট দেয় না)।
        # 🆕 ২১শ রাউন্ড (মালিকের স্ক্রিনশট-১ ফিক্স — "শুধু মনিটেক আসতেছে, ডাইরেক্ট আসতেছে না"):
        # flow='adcoin' (বিজ্ঞাপন-দেখে-কয়েন) আর flow='unlock_all' (৪-অ্যাড সব-আনলক)-এ ক্লায়েন্ট
        # **আগেই** মনিটেক/ডাইরেক্ট ৫০/৫০ রোল করে — এখানে আরেকবার রোল করলে ডাবল-রোল হয়ে
        # ডাইরেক্ট লিঙ্ক মাত্র ২৫%-এ নেমে যেত (বাকি ৭৫%-ই মনিটেক-জাতীয় দেখাত)। এই দুই ফ্লোতে
        # সার্ভার-রোল বাদ — পুল খালি এলে সরাসরি নরমাল পুল: ইউজার সত্যিকারের ৫০/৫০ রোটেশন দেখবে।
        _eff_pool = d.pool
        if not _eff_pool and not d.adult and d.flow not in ("adcoin", "unlock_all"):
            # 🆕 মিক্স রোটেশন (মালিকের নির্দেশ): পুল খালি গেটে অর্ধেক সময় মনিটেক, বাকি অর্ধেক নরমাল —
            # দুই পুলের লিঙ্কই ঘুরিয়ে ঘুরিয়ে যাবে; monetag-লিঙ্ক না থাকলে পিকার নিজেই নরমালে ফলব্যাক করে
            _eff_pool = "monetag" if random.random() < 0.5 else "normal"
        if _eff_pool == "monetag" and not d.adult:
            mt_cfg = await monetag_get_cfg()
            _mt_links = [str(e.get("value")) for e in (mt_cfg.get("entries") or [])
                         if e.get("type") == "link" and str(e.get("value") or "").startswith(("http://", "https://"))]
            if _mt_links:
                link, pool_size = random.choice(_mt_links), len(_mt_links)
            else:
                link, pool_size = await pick_link_for_user(uid, d.adult)
        else:
            link, pool_size = await pick_link_for_user(uid, d.adult)
        if not link: return {"ok": False, "msg": "no_link"}
        now = datetime.datetime.utcnow()
        res = await db.ad_gates.insert_one({
            "uid": uid, "movie_id": d.movieId, "adult": bool(d.adult), "link": link,
            # 🆕 মালিকের ১১শ রাউন্ড: flow='file_unlock' (প্রতি-কোয়ালিটি ডাইরেক্ট-লিঙ্ক আনলক) আর
            # flow='adcoin' (বিজ্ঞাপন-দেখে-কয়েনের ডাইরেক্ট-লিঙ্ক মোড) — দুটোই ১০ সেকেন্ড away-গেট
            "flow": d.flow if d.flow in ("watch", "download", "file_unlock", "adcoin", "unlock_all") else "download", "wait": int(wait_used),
            "pool": _eff_pool if _eff_pool in ("monetag", "normal", "adult") else "",
            "started_at": now, "away_ms": 0, "away_start": None, "beats": 0,
            "status": "running", "verified_at": None, "consumed_at": None})
        gid_str = str(res.inserted_id)
        # 🚫 (আগে এখানে টাইমার-শেষে "🔔 সময় শেষ!" বট-মেসেজের buzz-টাস্ক ছিল — মালিকের নতুন অটো-সেন্ড ফ্লোতে সেটা সম্পূর্ণ বাদ)
        # 🆕 ১৪শ রাউন্ড: now_ms = গেট-স্টার্টের সার্ভার-ঘড়ি (unix ms) — ক্লায়েন্ট verify-তে elapsed_ms
        # ব্যাকআপ-হিসাব পাঠায় (রিলোড/bfcache-কেসেও অ্যাডে-কাটানো সময় গোনা হয়)
        return {"ok": True, "gate_id": gid_str, "link": link,
                "wait": wait_used, "count": ac, "pool": pool_size, "now_ms": int(now.timestamp() * 1000)}
    except Exception as e:
        print(f"ad_gate_start error: {e}")
        return {"ok": False, "msg": "error"}

@app.post("/api/ad/beat")
async def ad_gate_beat(d: GateBeatModel):
    """📡 অ্যাওয়ে-বিকন: মিনি অ্যাপ লুকালে (অ্যাড খুলল) 'away', ফিরলে 'back' — সার্ভার আসল
    অ্যাড-দেখার সময় হিসাব করে। ক্লায়েন্ট টাইমার বদলেও এই হিসাব বদলানো যায় না।"""
    try:
        uid = await _gate_uid_guard(d.initData)
        if uid == 0: return {"ok": False}
        try: gid = ObjectId(d.gateId)
        except Exception: return {"ok": False}
        gate = await db.ad_gates.find_one({"_id": gid, "uid": uid, "status": "running"})
        if not gate: return {"ok": False}
        now = datetime.datetime.utcnow()
        if d.phase == "away":
            if gate.get("away_start") is None:
                await db.ad_gates.update_one({"_id": gid}, {"$set": {"away_start": now}, "$inc": {"beats": 1}})
        elif d.phase == "back":
            a_start = gate.get("away_start")
            if a_start is not None:
                away_add = int((now - a_start).total_seconds() * 1000)
                await db.ad_gates.update_one({"_id": gid}, {"$inc": {"away_ms": max(0, away_add), "beats": 1},
                                                           "$set": {"away_start": None}})
        return {"ok": True}
    except Exception as e:
        print(f"ad_gate_beat error: {e}")
        return {"ok": False}

@app.post("/api/ad/verify")
async def ad_gate_verify(d: GateVerifyModel):
    """✅ গেট যাচাই — সার্ভারের হিসাবই চূড়ান্ত (TTL এক্সপায়ার নেই — ইউজার-ফ্রেন্ডলি):
    • সার্ভারের আসল সময় (start→verify) ≥ wait হবে — বিকন মোবাইলে দেরিতে/অসম্পূর্ণ এলেও ভুল হবে না
    • away_ms (বিকন-হিসাব) বড় হলে সেটাই গোনা হয় — দুই হিসাবের মধ্যে বড়টাই কাউন্ট
    → কনসোল দিয়ে চেষ্টা করলেও অন্তত wait সেকেন্ড আসল সময় না গেলে ভেরিফাই হবে না।"""
    try:
        uid = await _gate_uid_guard(d.initData)
        if uid == 0: return {"ok": False, "msg": "auth"}
        try: gid = ObjectId(d.gateId)
        except Exception: return {"ok": False, "msg": "bad_gate"}
        gate = await db.ad_gates.find_one({"_id": gid, "uid": uid})
        if not gate: return {"ok": False, "msg": "bad_gate"}
        # ⏱️ গেটের নিজের সেভ করা wait-ই সত্যি (Watch Now গেট ৫, ডাউনলোড গেট ১০ — আলাদা)।
        # পুরনো গেটে wait না থাকলে বর্তমান ad_wait সেটিং — আগের আচরণ অক্ষত।
        try: aw = int(gate.get("wait") or 0) or (await gate_get_settings())[0]
        except Exception: aw = (await gate_get_settings())[0]
        now = datetime.datetime.utcnow()
        if gate["status"] == "verified": return {"ok": True, "done": True, "remain": 0}
        if gate["status"] != "running": return {"ok": False, "msg": "expired"}
        started = gate["started_at"]
        elapsed_ms = int((now - started).total_seconds() * 1000)
        away_start = gate.get("away_start")
        away_ms = int(gate.get("away_ms") or 0) + (int((now - away_start).total_seconds() * 1000) if away_start else 0)
        beats = int(gate.get("beats") or 0)
        # 🛡️ নির্ভুল হিসাব: সার্ভারের আসল সময় (started_at → এখন) সবসময় গোনা হয়; away_ms বড়
        # হলে শুধু সেটা নেওয়া হয়। আগে বিকন এলে away_ms-ই প্রাধান্য পেত — কিন্তু অনেক মোবাইলে
        # অ্যাড খোলার সময় Android ব্যাকগ্রাউন্ড-ফ্রিজে বিকন দেরিতে/অসম্পূর্ণ আসে → ইউজার ১০ সেকেন্ড
        # দেখার পরও "৮ সেকেন্ড বাকি" ভুয়া উত্তর পেত। এখন আসল সময়ই প্রাধান্য পাবে — ভুয়া মেসেজ শূন্য।
        # 🆕 মালিকের ১১শ রাউন্ড (স্ক্রিনশট-৩): নতুন কঠোর-গেট ফ্লোতে (প্রতি-কোয়ালিটি আনলক, অ্যাডকয়েন,
        # সব-আনলক অ্যাড) **আসল অ্যাড-পেজে থাকার সময়ই (away_ms) শুধু গোনা হয়** — ইউজার ২-৩ সেকেন্ডে
        # অ্যাড ক্রস করে ফিরে এলে ভেরিফাই হবে না; মিনি-অ্যাপ "আপনি X সেকেন্ড দেখেছেন" বার্তা দেখিয়ে
        # আবার দেখতে বলবে। বাইপাস একদম বন্ধ। পুরনো ডাউনলোড/ওয়াচ গেট আগের ইউজার-ফ্রেন্ডলি হিসাবেই।
        # 🆕 মালিকের ১৩শ রাউন্ড (স্ক্রিনশট-১/২/৩): "আপনি দেখেছেন ০ সেকেন্ড" সমস্যার মূল-ফিক্স —
        # টেলিগ্রামের ইন-অ্যাপ ব্রাউজারে অ্যাড খুললে বিকন/ফোকাস-ইভেন্ট অনেক মোবাইলে আসেই না,
        # ফলে away_ms ০ থেকে যেত আর ১০ সেকেন্ড অ্যাড দেখার পরও গেট আটকে যেত (কাউন্ট হত না)।
        # এখন সব ফ্লোতে **সার্ভারের আসল সময়ই (started_at → verify) হিসাব** — away_ms বড় হলে সেটাই নেয়।
        # 🆕 মালিকের ১৫শ রাউন্ড: হুবহু আগের (রিপো) হিসাব — সার্ভারের আসল সময় আর away-বিকন-এর
        # সর্বোচ্চটা — আগের বাইপাস-সিস্টেম যেমন ছিল তেমনই (অন্তত wait সেকেন্ড না গেলে পাস নয়)।
        effective_ms = max(away_ms, elapsed_ms)
        remain_ms = max(0, aw * 1000 - effective_ms)
        if remain_ms <= 1200:  # ১.২ সেকেন্ড নেটওয়ার্ক-গ্রেস
            await db.ad_gates.update_one({"_id": gid}, {"$set": {"status": "verified", "verified_at": now, "suspect": beats == 0}})
            return {"ok": True, "done": True, "remain": 0}
        return {"ok": True, "done": False, "remain": int(remain_ms / 1000) + 1}
    except Exception as e:
        print(f"ad_gate_verify error: {e}")
        return {"ok": False, "msg": "error"}

@app.post("/api/ad/abort")
async def ad_gate_abort(d: GateVerifyModel):
    """🚪 ইউজার গেট বন্ধ করে দিলে (BACK বাটন/মোডাল ক্লোজ) — চলমান গেট বাতিল"""
    try:
        uid = await _gate_uid_guard(d.initData)
        if uid == 0: return {"ok": False}
        try: gid = ObjectId(d.gateId)
        except Exception: return {"ok": False}
        _ab = await db.ad_gates.update_one({"_id": gid, "uid": uid, "status": "running"}, {"$set": {"status": "aborted"}})
        return {"ok": True}
    except Exception:
        return {"ok": False}

async def gate_check_and_consume(uid: int, movie_id: str, is_vip: bool):
    """🔐 /api/send-এর গেট-প্রহরী: VIP ছাড়া ভেরিফাইড গেট সংখ্যা < ad_count হলে ফাইল না।
    ⚠️ Watch Now গেট (flow=watch) এখানে গোনা হয় না — ওটা শুধু ফাইলের পেজ খোলার গেট;
    ফাইল পেতে ডাউনলোড গেট (ad_wait সেকেন্ড) আগের মতোই লাগবে — মালিকের নির্দেশ:
    ডাউনলোড গেটের ১০ সেকেন্ড অক্ষত থাকবে।
    রিটার্ন: (চলবে কি না, ভেরিফাইড গেট, দরকার) — খরচ (consume) আলাদা ফাংশনে"""
    if is_vip: return True, 0, 0
    # 🎬 মালিকের ১০ম রাউন্ড: ইউজার এই মুভি/সিরিজ আগেই আনলক করে থাকলে (অ্যাড বা ৩০ কয়েন) → গেট-ফ্রি,
    # সব কোয়ালিটি সরাসরি ডেলিভারি — আনলক পারমানেন্ট (user.unlocked_movies)
    # 🆕 মালিকের ১১শ রাউন্ড: প্রতি-কোয়ালিটি আনলকও (unlocked_files) গেট-ফ্রি — শুধু আনলকড ফাইলটাই
    try:
        _u_unl = await db.users.find_one({"user_id": uid}, {"unlocked_movies": 1, "unlocked_files": 1, "unlocked_files_at": 1, "unlocked_movies_at": 1})
        if _u_unl:
            _af, _am = _active_unlocks(_u_unl)  # 🔓 ২৪-ঘণ্টা নিয়ম: মেয়াদ-উত্তীর্ণ আনলক আর গোনা হয় না
            if movie_id in _am or movie_id in _af: return True, 0, 0
    except Exception: pass
    _, ac = await gate_get_settings()
    since = datetime.datetime.utcnow() - datetime.timedelta(minutes=15)
    cnt = await db.ad_gates.count_documents({"uid": uid, "movie_id": movie_id,
                                            "flow": {"$ne": "watch"},
                                            "status": "verified", "verified_at": {"$gte": since}})
    return cnt >= ac, cnt, ac

async def gate_consume(uid: int, movie_id: str):
    """🧾 ডেলিভারি হয়ে গেলে ভেরিফাইড গেটগুলো consumed মার্ক — একবারের গেট = একবারের ফাইল (রিপ্লে আটকায়)।
    Watch Now গেট এখানেও বাদ (ওটা ফাইল-ডেলিভারির গেট নয় — নিজের টাইমারেই শেষ)"""
    _, ac = await gate_get_settings()
    since = datetime.datetime.utcnow() - datetime.timedelta(minutes=15)
    gates = await db.ad_gates.find({"uid": uid, "movie_id": movie_id, "flow": {"$ne": "watch"},
                                    "status": "verified",
                                    "verified_at": {"$gte": since}}).sort("verified_at", -1).to_list(ac)
    for g in gates:
        await db.ad_gates.update_one({"_id": g["_id"]}, {"$set": {"status": "consumed", "consumed_at": datetime.datetime.utcnow()}})

# 📊 অ্যাডমিন ফানেল API — ইম্প্রেশন কম হচ্ছে কেন এখন ডাটা দিয়ে দেখা যাবে:
# গেট খুলেছে (start) → পুরো সময় দেখে ফিরেছে (verified) → ফাইল নিয়েছে (delivered)
# 🧹 ৭-দিনের স্ট্যাটস সিস্টেম (মালিকের নির্দেশ): শুধু এই বটের গেট-কাউন্টই এখানে জমা হয়,
# ৭ দিনের ডাটা দেখানো হয়, আর ৭ দিন পার হলে পুরনো রেকর্ড নিজে নিজে মুছে ফ্রেশ শুরু হয়।
_last_gate_cleanup = 0.0  # ঘণ্টায় একবারই ক্লিন-আপ চালানোর থ্রটল
async def cleanup_old_gates():
    """🧹 ৭ দিনের পুরনো গেট-স্ট্যাট ডিলিট (মঙ্গো-TTL-এর সাথে ডাবল-নিরাপত্তা; TTL ব্যাকগ্রাউন্ডে
    একটু দেরি করলেও প্যানেল খুললেই এই ফাংশন ফ্রেশ করে দেয়)"""
    global _last_gate_cleanup
    now_ts = datetime.datetime.utcnow().timestamp()
    if now_ts - _last_gate_cleanup < 3600: return  # ঘণ্টায় একবারই যথেষ্ট
    _last_gate_cleanup = now_ts
    cutoff = datetime.datetime.utcnow() - datetime.timedelta(days=7)
    try: await db.ad_gates.delete_many({"started_at": {"$lt": cutoff}})
    except Exception as e: print(f"cleanup_old_gates error: {e}")

@app.get("/api/admin/funnel")
async def admin_funnel(auth: bool = Depends(verify_admin)):
    try:
        await cleanup_old_gates()  # 🧹 ৭ দিন পার হলে পুরনো রেকর্ড নিজেই মুছে ফেলো
        now = datetime.datetime.utcnow()
        d7 = now - datetime.timedelta(days=7)
        out = {}
        for name, since in (("d7", d7), ("all", None)):
            # 🛡️ গেট consume হলেও verified_at থেকে যায় — তাই ভেরিফাই/ডেলিভারি গোনা হয়
            # টাইমস্ট্যাম্প দিয়ে (স্ট্যাটাস দিয়ে নয়), ফানেলে কেউ হারায় না
            starts = await db.ad_gates.count_documents({"started_at": {"$gte": since}} if since else {})
            verified = await db.ad_gates.count_documents({"verified_at": {"$gte": since}} if since else {"verified_at": {"$exists": True}})
            delivered = await db.ad_gates.count_documents({"consumed_at": {"$gte": since}} if since else {"status": "consumed"})
            suspect = await db.ad_gates.count_documents({"suspect": True, "verified_at": {"$gte": since}} if since else {"suspect": True})
            out[name] = {"starts": starts, "verified": verified, "delivered": delivered,
                         "suspect": suspect,
                         "complete_pct": round(delivered * 100.0 / starts, 1) if starts else 0.0}
        # 🔗 লিংক-ভিত্তিক পারফরম্যান্স (৭ দিন): কোন লিংক কতবার খুলেছে, কতটায় পুরো দেখা হয়েছে —
        # শুধু এই বটের মিনি-অ্যাপ থেকে খোলা গেটই এখানে আসে (অ্যাপ/অন্য-জায়গার কাউন্ট মেশে না)
        per_link = await db.ad_gates.aggregate([
            {"$match": {"started_at": {"$gte": d7}}},
            {"$group": {"_id": {"link": "$link", "adult": "$adult"},
                        "starts": {"$sum": 1},
                        "verified": {"$sum": {"$cond": [{"$in": ["$status", ["verified", "consumed"]]}, 1, 0]}}}},
            {"$sort": {"starts": -1}}, {"$limit": 25}]).to_list(25)
        links_out = [{"link": r["_id"]["link"], "adult": r["_id"]["adult"],
                      "starts": r["starts"], "verified": r["verified"]} for r in per_link]
        # 👥 ইউজার-স্প্লিট: ৭ দিনে কত ইউনিক ইউজার গেটে ডাকা খেয়েছে
        uniq_users = len(await db.ad_gates.distinct("uid", {"started_at": {"$gte": d7}}))
        # 🔎 মালিকের ১১শ রাউন্ড: "কে কতটা অ্যাডস দেখলো" — ৭ দিনে টপ-ভিউয়ার লিস্ট (কে, কতবার খুলেছে,
        # কতবার পুরো দেখেছে); ৭ দিন পর গেট-ডক অটো-ক্লিন হওয়ায় লিস্টও নিজে ফ্রেশ হয়
        top_viewers = await db.ad_gates.aggregate([
            {"$match": {"started_at": {"$gte": d7}}},
            {"$group": {"_id": "$uid", "views": {"$sum": 1},
                        "verified": {"$sum": {"$cond": [{"$in": ["$status", ["verified", "consumed"]]}, 1, 0]}}}},
            {"$sort": {"views": -1}}, {"$limit": 15}]).to_list(15)
        # 🆕 ১২শ রাউন্ড: আইডির পাশে নাম + @username (না থাকলে Unknown) — প্যানেলে সুন্দর দেখাবে
        # 🆕 ১৪শ রাউন্ড (স্ক্রিনশট-৯): **১ দিনের ভিউও** (মালিক: ১ দিন + ৭ দিন দুটোই) + ফুল-নেম
        d1 = now - datetime.timedelta(days=1)
        top_viewers_1d = await db.ad_gates.aggregate([
            {"$match": {"started_at": {"$gte": d1}}},
            {"$group": {"_id": "$uid", "views": {"$sum": 1},
                        "verified": {"$sum": {"$cond": [{"$in": ["$status", ["verified", "consumed"]]}, 1, 0]}}}},
            {"$sort": {"views": -1}}, {"$limit": 15}]).to_list(15)
        _vuids = [r["_id"] for r in top_viewers] + [r["_id"] for r in top_viewers_1d]
        _umap = {}
        try:
            async for _ud in db.users.find({"user_id": {"$in": _vuids}}, {"user_id": 1, "first_name": 1, "username": 1}):
                _umap[_ud["user_id"]] = (str(_ud.get("first_name") or "").strip(), str(_ud.get("username") or "").strip().lstrip("@"))
        except Exception: pass
        def _viewer_row(r):
            return {"uid": r["_id"], "views": r["views"], "verified": r["verified"],
                    "name": _umap.get(r["_id"], ("", ""))[0] or "", "username": _umap.get(r["_id"], ("", ""))[1] or ""}
        viewers_out = [_viewer_row(r) for r in top_viewers]
        viewers_1d_out = [_viewer_row(r) for r in top_viewers_1d]
        # ℹ️ পুরনো প্যানেল-ক্যাশ যেন না ভাঙে — আগের h24/unique_users_24h কী-গুলোও একই ৭-দিনের ভ্যালুসহ পাঠানো হচ্ছে
        return {"ok": True, "d7": out.get("d7"), "h24": out.get("d7"), "all": out.get("all"),
                "links": links_out, "viewers": viewers_out, "viewers_1d": viewers_1d_out,
                "unique_users_7d": uniq_users, "unique_users_24h": uniq_users}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

# ⚙️ অ্যাডমিন কনফিগ API — প্যানেল থেকে সব নিয়ন্ত্রণ (লিংক পুল, টাইমিং, ব্যানার)
@app.get("/api/admin/config")
async def admin_get_config(auth: bool = Depends(verify_admin)):
    dl = await db.settings.find_one({"id": "direct_links"}); links = (dl or {}).get("links", []) or []
    adl = await db.settings.find_one({"id": "adult_direct_links"}); alinks = (adl or {}).get("links", []) or []
    aw, ac = await gate_get_settings()
    ww = await watch_wait_get()
    banners = await get_setting("banners_enabled", False)
    # 🆕 সিস্টেম-টাইমার (মালিকের নতুন নির্দেশ): ইউজার-ফাইল ডিলিট / ব্রডকাস্ট-লগ ডিলিট / Watch-Now কার্ড ডিলিট
    _dt = await db.settings.find_one({"id": "del_time"})
    _dt_m = int(_dt.get("minutes", 60)) if _dt else 60
    _bd = await db.settings.find_one({"id": "bcast_del"})
    _bd_h = int(_bd.get("value", 24)) if _bd else 24
    _sc = int(await get_setting("start_card_del", 30))
    # 🆕 মালিকের নতুন নির্দেশ: রিকোয়েস্ট "খুলে দেখুন" → নোটিফিকেশন+কার্ড অটো-ডিলিট সেকেন্ড (ডিফল্ট ১৫)
    _rd = int(await get_setting("req_del_sec", 15))
    return {"ok": True, "links": links, "adult_links": alinks,
            "ad_wait": aw, "watch_wait": ww, "ad_count": ac, "banners_enabled": bool(banners),
            # 🆕 মালিকের ১১শ রাউন্ড: কয়েন-সেটিং + দুই গেটের সুইচ
            "coin_per_quality": int(await get_setting("coin_per_quality", 10)),
            "adcoin_reward": int(await get_setting("adcoin_reward", 5)),
            "adcoin_daily": int(await get_setting("adcoin_daily", 3)),
            "adcoin_cooldown_h": int(await get_setting("adcoin_cooldown_h", 12)),
            "direct_ads_enabled": bool(await get_setting("direct_ads_enabled", True)),
            # 🆕 সিস্টেম-টাইমার কন্ট্রোল — সব অ্যাডমিন প্যানেল থেকে বদলানো যায়
            "del_minutes": _dt_m, "bcast_hours": _bd_h, "start_card_sec": _sc, "req_del_sec": _rd,
            "monetag": await monetag_get_cfg()}

class AdminConfigModel(BaseModel):
    ad_wait: int | None = None
    watch_wait: int | None = None
    ad_count: int | None = None
    banners_enabled: bool | None = None
    # 🆕 মালিকের ১১শ রাউন্ড: কয়েন-সেটিং + দুই গেটের সুইচ
    coin_per_quality: int | None = None
    adcoin_reward: int | None = None
    adcoin_daily: int | None = None
    adcoin_cooldown_h: int | None = None
    direct_ads_enabled: bool | None = None
    # 🆕 সিস্টেম-টাইমার (মালিকের নতুন নির্দেশ): ৩টা অটো-ডিলিট টাইমার প্যানেল থেকে কন্ট্রোল
    del_minutes: int | None = None        # ইউজার পাওয়া ফাইল কত মিনিট পরে অটো-ডিলিট (/settime-এর সাথে সিঙ্ক)
    bcast_hours: int | None = None        # ব্রডকাস্ট/লগ মেসেজ কত ঘণ্টা পরে অটো-ডিলিট (/setbcastdel-এর সাথে সিঙ্ক)
    start_card_sec: int | None = None     # লগ-চ্যানেল Watch Now → স্টার্ট-কমান্ড পোস্টার-কার্ড কত সেকেন্ড পরে অটো-ডিলিট
    req_del_sec: int | None = None        # 🆕 রিকোয়েস্ট "খুলে দেখুন" → নোটিফিকেশন+মুভি-কার্ড দুটোই কত সেকেন্ড পরে অটো-ডিলিট (ডিফল্ট ১৫)

@app.post("/api/admin/config")
async def admin_set_config(d: AdminConfigModel, auth: bool = Depends(verify_admin)):
    try:
        if d.ad_wait is not None:
            v = max(5, min(120, int(d.ad_wait)))
            await db.settings.update_one({"id": "ad_wait"}, {"$set": {"value": v}}, upsert=True)
        if d.watch_wait is not None:
            # ⏱️ Watch Now গেটের আলাদা টাইমার (ডিফল্ট ৫) — ডাউনলোড গেটের ad_wait থেকে সম্পূর্ণ আলাদা
            v = max(5, min(120, int(d.watch_wait)))
            await db.settings.update_one({"id": "watch_wait"}, {"$set": {"value": v}}, upsert=True)
        if d.ad_count is not None:
            v = max(1, min(5, int(d.ad_count)))
            await db.settings.update_one({"id": "ad_count"}, {"$set": {"value": v}}, upsert=True)
        if d.banners_enabled is not None:
            await db.settings.update_one({"id": "banners_enabled"}, {"$set": {"value": bool(d.banners_enabled)}}, upsert=True)
        # 🆕 মালিকের ১১শ রাউন্ড: কয়েন-সেটিং + গেট-সুইচ
        if d.coin_per_quality is not None:
            await db.settings.update_one({"id": "coin_per_quality"}, {"$set": {"value": max(1, min(500, int(d.coin_per_quality)))}}, upsert=True)
        if d.adcoin_reward is not None:
            await db.settings.update_one({"id": "adcoin_reward"}, {"$set": {"value": max(1, min(100, int(d.adcoin_reward)))}}, upsert=True)
        if d.adcoin_daily is not None:
            await db.settings.update_one({"id": "adcoin_daily"}, {"$set": {"value": max(1, min(20, int(d.adcoin_daily)))}}, upsert=True)
        if d.adcoin_cooldown_h is not None:
            await db.settings.update_one({"id": "adcoin_cooldown_h"}, {"$set": {"value": max(1, min(72, int(d.adcoin_cooldown_h)))}}, upsert=True)
        if d.direct_ads_enabled is not None:
            await db.settings.update_one({"id": "direct_ads_enabled"}, {"$set": {"value": bool(d.direct_ads_enabled)}}, upsert=True)
        # 🆕 সিস্টেম-টাইমার: ইউজার-ফাইল ডিলিট (মিনিট) — বট-কমান্ড /settime এবং deliver_movie_file একই "del_time" কী পড়ে
        if d.del_minutes is not None:
            v = max(1, min(4320, int(d.del_minutes)))  # ১ মিনিট – ৭২ ঘণ্টা
            await db.settings.update_one({"id": "del_time"}, {"$set": {"minutes": v}}, upsert=True)
        # 🆕 সিস্টেম-টাইমার: ব্রডকাস্ট/লগ মেসেজ ডিলিট (ঘণ্টা, ০ = অফ) — /setbcastdel এবং run_movie_broadcast একই কী পড়ে
        if d.bcast_hours is not None:
            v = max(0, min(720, int(d.bcast_hours)))
            await db.settings.update_one({"id": "bcast_del"}, {"$set": {"value": v}}, upsert=True)
        # 🆕 সিস্টেম-টাইমার: Watch-Now পোস্টার-কার্ড ডিলিট (সেকেন্ড) — _start_flow এর m_-ব্লক এই কী পড়ে
        if d.start_card_sec is not None:
            v = max(5, min(600, int(d.start_card_sec)))  # ৫ সেকেন্ড – ১০ মিনিট
            await db.settings.update_one({"id": "start_card_del"}, {"$set": {"value": v}}, upsert=True)
        # 🆕 সিস্টেম-টাইমার: রিকোয়েস্ট "খুলে দেখুন" → নোটিফিকেশন+মুভি-কার্ড ডিলিট (সেকেন্ড) — reqview_open_cb এই কী পড়ে
        if d.req_del_sec is not None:
            v = max(5, min(600, int(d.req_del_sec)))  # ৫ সেকেন্ড – ১০ মিনিট
            await db.settings.update_one({"id": "req_del_sec"}, {"$set": {"value": v}}, upsert=True)
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

class AdminLinkModel(BaseModel):
    pool: str  # 'normal' | 'adult'
    action: str  # 'add' | 'del'
    url: str

@app.post("/api/admin/links")
async def admin_links(d: AdminLinkModel, auth: bool = Depends(verify_admin)):
    try:
        key = "adult_direct_links" if d.pool == "adult" else "direct_links"
        url = (d.url or "").strip()
        if not url.startswith(("http://", "https://")): return {"ok": False, "msg": "bad_url"}
        if d.action == "add":
            await db.settings.update_one({"id": key}, {"$addToSet": {"links": url}}, upsert=True)
        elif d.action == "del":
            await db.settings.update_one({"id": key}, {"$pull": {"links": url}})
        else: return {"ok": False, "msg": "bad_action"}
        cfg = await db.settings.find_one({"id": key})
        return {"ok": True, "links": (cfg or {}).get("links", []) or []}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

# ✅ Rate Limiter / Queue System added to prevent Telegram Ban
send_semaphore = asyncio.Semaphore(20)

class SendRequestModel(BaseModel):
    userId: int; movieId: str; initData: str

# 📦 কমন ডেলিভারি হেল্পার: ওয়েব অ্যাপের /api/send এবং /start এর পেন্ডিং ডেলিভারি — দুই জায়গায় একই ক্যাপশন/লজিক
# রিটার্ন: (সফল হলো কিনা, ফেলের কারণ) — 'forbidden' মানে ইউজার বটকে এখনো START করেনি
# 🆕 ১২শ রাউন্ড: short_caption=True → বাল্ক-ডেলিভারির পরের ফাইলগুলোতে ছোট ক্যাপশন (টাইটেল+কোয়ালিটি যথেষ্ট)
async def deliver_movie_file(uid: int, m: dict, short_caption: bool = False):
    now = datetime.datetime.utcnow()
    user_data = await db.users.find_one({"user_id": uid})
    is_vip = user_data and user_data.get("vip_until", now) > now
    protect_cfg = await db.settings.find_one({"id": "protect_content"})
    is_protected = protect_cfg.get("status", False) if protect_cfg else False
    time_cfg = await db.settings.find_one({"id": "del_time"})
    del_minutes = time_cfg['minutes'] if time_cfg else 60
    tg_cfg = await db.settings.find_one({"id": "tg_link"})
    tg_link = tg_cfg.get("url", "https://t.me/addlist/MwbWNafSFK4yZjhl") if tg_cfg else "https://t.me/addlist/MwbWNafSFK4yZjhl"

    if short_caption:
        caption = f"🎥 <b>{m['title']} [{m.get('quality', '')}]</b>"
    else:
        base_caption = f"🎥 <b>{m['title']} [{m.get('quality', '')}]</b>\n\n📥 Join: {tg_link}"
        # 🆕 মালিকের ১২শ রাউন্ড (স্ক্রিনশট-১): নিয়ম **একটাই** — VIP হোক বা না-হোক, সবার ফাইল
        # del_minutes (ডিফল্ট ৬০ মিনিট) পর অটো-ডিলিট। আগের "VIP: কখনো ডিলিট হবে না" সুবিধা বাদ।
        # VIP-এর লাভ: অ্যাড না দেখে আবার আবার নিতে পারবে। সবাই সংক্ষিপ্ত সতর্কতা পাবে।
        caption = (base_caption + f"\n\n⏳ <b>সতর্কতা:</b> সিকিউরিটির জন্য এই ফাইলটি <b>{del_minutes} মিনিট</b> পর অটোমেটিক ডিলিট হয়ে যাবে — "
                   f"দয়া করে ফরওয়ার্ড করে বা সেভ করে রাখুন। আবার দরকার হলে মুভি-পোস্টারে ক্লিক করে যেকোনো সময় আবার নিতে পারবেন!")

    # 📤 শেয়ার-সিস্টেম (মালিকের নতুন নির্দেশ): প্রতিটা ডেলিভারি-মেসেজে মুভির লিঙ্ক + শেয়ার বাটন —
    # "আপনার বন্ধুদেরকে এই লিঙ্কটা শেয়ার করলে সে-ও আপনার মতন এই মুভিটা দেখতে পারবে।"
    # লিঙ্ক = মিনি-অ্যাপ ডিপ-লিঙ্ক (?startapp=<movie_id>) → বন্ধু ক্লিক করলেই সেইম মুভির পেজে চলে আসবে;
    # নতুন বন্ধু হলে START চেপে ইউজার হয়ে যাবে (মালিকের নির্দেশমতো), তারপর একই অ্যাড-ফ্লোতে ফাইল পাবে।
    share_kb = None
    if not short_caption:  # 🆕 বাল্ক-ডেলিভারির পরের ফাইলে শেয়ার-লাইন নেই (নয়েজ কম)
        try:
            _share_url = f"https://t.me/{BOT_USERNAME}?startapp={m['_id']}"
            _share_txt = "🎬 এই মুভিটা দেখুন! লিঙ্কে ক্লিক করলেই আমার মতো আপনিও এই মুভিটা দেখতে পারবেন 👇"
            _share_line = (f"\n\n🔗 <b>বন্ধুদের সাথে শেয়ার করুন:</b> নিচের লিঙ্কটা বন্ধুকে পাঠালে সে-ও আপনার মতো এই মুভিটি দেখতে পারবে!\n{_share_url}")
            if len(caption) + len(_share_line) <= 1000:  # ক্যাপশন-লিমিট ১০২৪ — নিরাপদে ঢোকানো হবে
                caption += _share_line
            share_kb = types.InlineKeyboardMarkup(inline_keyboard=[[
                types.InlineKeyboardButton(text="📤 বন্ধুদের সাথে শেয়ার করুন",
                    url="https://t.me/share/url?url=" + urllib.parse.quote_plus(_share_url) + "&text=" + urllib.parse.quote_plus(_share_txt))]])
        except Exception as _se:
            print(f"share-build warning (ফাইল তবুও যাবে): {_se}")

    try:
        sent_msg = None
        # 🔇 ফাইল-মেসেজ সবসময় সাইলেন্ট (disable_notification=True) — ফাইল আসার সময় ফোন কাঁপবে না।
        # (আগের gate_timer_buzz-ভাইব্রেশন সিস্টেমটাও এখন বাদ — মালিকের নতুন অটো-সেন্ড ফ্লোতে দরকার নেই)
        try:
            if m.get("file_type") == "video":
                sent_msg = await bot.send_video(uid, m['file_id'], caption=caption, parse_mode="HTML", protect_content=is_protected, disable_notification=True, reply_markup=share_kb)
            else:
                sent_msg = await bot.send_document(uid, m['file_id'], caption=caption, parse_mode="HTML", protect_content=is_protected, disable_notification=True, reply_markup=share_kb)
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
            if m.get("file_type") == "video":
                sent_msg = await bot.send_video(uid, m['file_id'], caption=caption, parse_mode="HTML", protect_content=is_protected, disable_notification=True, reply_markup=share_kb)
            else:
                sent_msg = await bot.send_document(uid, m['file_id'], caption=caption, parse_mode="HTML", protect_content=is_protected, disable_notification=True, reply_markup=share_kb)
        if sent_msg:
            # 🆕 ১২শ রাউন্ড: VIP/নন-VIP সবার ফাইল অটো-ডিলিট-লিস্টে (এক নিয়ম সবার জন্য)
            delete_at = now + datetime.timedelta(minutes=del_minutes)
            await db.auto_delete.insert_one({"chat_id": uid, "message_id": sent_msg.message_id, "delete_at": delete_at})
            return True, None
        return False, "send_failed"
    except TelegramForbiddenError:
        # 🎯 বট নতুন ইউজারকে নিজে থেকে মেসেজ পাঠাতে পারে না (START করেননি) → পেন্ডিং হিসেবে সেভ হবে
        return False, "forbidden"
    except Exception as e:
        print(f"Deliver file error: {e}")
        return False, "error"

@app.post("/api/send")
async def send_file(d: SendRequestModel):
    if d.userId == 0 or d.userId in banned_cache or not validate_tg_data(d.initData): return {"ok": False}
    # 🛡️ আইডি-ম্যাচ: initData-র আসল ইউজার আইডি আর পাঠানো userId আলাদা হলে রিজেক্ট
    # (আগে initData শুধু লগইন প্রমাণ হতো — এখন uid মিলতে হবে, ভুয়া/ধার-করা আইডি চলবে না)
    real_uid, _ = tg_user_from_init(d.initData)
    if not real_uid or real_uid != d.userId: return {"ok": False, "gate_required": True}

    async with send_semaphore:
        try:
            m = await db.movies.find_one({"_id": ObjectId(d.movieId)})
            if not m:
                return {"ok": False, "msg": "Movie not found"}

            now = datetime.datetime.utcnow()
            user_data = await db.users.find_one({"user_id": d.userId})
            is_vip = bool(user_data and user_data.get("vip_until", now) > now)
            # 🛡️ সার্ভার-সাইড গেট-প্রহরী: ভেরিফাইড অ্যাড-গেট না থাকলে ফাইল নয় (PC/DevTools বাইপাস বন্ধ)
            gate_ok, have, need = await gate_check_and_consume(d.userId, d.movieId, is_vip)
            if not gate_ok:
                return {"ok": False, "gate_required": True, "have": have, "need": need}

            # 🆕 মালিকের ১২শ রাউন্ড: সব-আনলক (VIP, বা ৪-অ্যাড/কয়েনে "সব কোয়ালিটি আনলক") ইউজার
            # যেকোনো **একটা** কোয়ালিটি/এপিসোডে ক্লিক করলেই ওই টাইটেলের **সব ফাইল সিরিয়াল** ডেলিভারি —
            # একটা একটা করে ক্লিক করার বিরক্তি নেই (EP 129→130→131… ক্রমানুসারে)।
            # ৬০-মিনিট অটো-ডিলিট নিয়ম প্রতিটা ফাইলেই থাকবে (deliver_movie_file-ই সামলায়)।
            _af_s, _am_s = _active_unlocks(user_data)  # 🔓 ২৪-ঘণ্টা নিয়ম: মেয়াদ-শেষ আনলকে সব-ফাইল ডেলিভারি নয়
            if is_vip or (d.movieId in _am_s):
                sib_docs = await db.movies.find({"title": m["title"]}).to_list(300)
                if len(sib_docs) > 1:
                    _files = [{"id": str(x["_id"]), "quality": x.get("quality", ""), "doc": x} for x in sib_docs]
                    try:
                        _ordered = sort_series_files(_files)  # EP1→…/কোয়ালিটি ন্যাচারাল-সর্ট (সিরিয়াল ক্রম)
                    except Exception:
                        _ordered = _files
                    sent_cnt = 0
                    for _i, _f in enumerate(_ordered):
                        ok_i, _ = await deliver_movie_file(d.userId, _f["doc"], short_caption=(_i > 0))
                        if ok_i:
                            sent_cnt += 1
                            await db.user_unlocks.update_one({"user_id": d.userId, "movie_id": _f["id"]}, {"$set": {"unlocked_at": now}}, upsert=True)
                        await asyncio.sleep(0.35)  # সিরিয়াল — টেলিগ্রাম ফ্লাড-সেফ
                    if sent_cnt:
                        await db.movies.update_one({"_id": ObjectId(d.movieId)}, {"$inc": {"clicks": sent_cnt}})
                        return {"ok": True, "all_files": True, "count": sent_cnt}
                    return {"ok": False, "msg": "send_failed"}

            ok, reason = await deliver_movie_file(d.userId, m)
            if ok:
                await db.movies.update_one({"_id": ObjectId(d.movieId)}, {"$inc": {"clicks": 1}})
                await db.user_unlocks.update_one({"user_id": d.userId, "movie_id": d.movieId}, {"$set": {"unlocked_at": now}}, upsert=True)
                # 🧾 ডেলিভারি সফল → গেট খরচ (একবারের গেট = একবারের ফাইল)
                if not is_vip: await gate_consume(d.userId, d.movieId)
                return {"ok": True}
            if reason == "forbidden":
                # 🎯 নতুন ইউজার: অ্যাড দেখা শেষ করেছে কিন্তু বটকে START করেনি →
                # ফাইলটি পেন্ডিং সেভ হলো। "বটে যান" চেপে START করলেই এই ফাইল অটোমেটিক ডেলিভারি হবে।
                # (গেট এখনো verified আছে — START-এ পেন্ডিং ডেলিভারি হওয়ার পর ফানেলে ধরা পড়বে;
                #  ডেলিভারি ব্যর্থ হলে ইউজার যেন দ্বিতীয়বার অ্যাড না দেখতে বাধ্য হয়)
                await db.pending_files.update_one(
                    {"user_id": d.userId},
                    {"$set": {"movie_id": d.movieId, "title": m.get("title", ""), "created_at": now}},
                    upsert=True)
                return {"ok": False, "new_user": True, "bot_username": BOT_USERNAME, "movie_id": d.movieId}
            return {"ok": False}

        except Exception as e:
            print(f"Send File Error: {e}")
            return {"ok": False, "msg": "Server error"}

@app.get("/api/favs/{uid}")
async def get_favs(uid: int):
    user = await db.users.find_one({"user_id": uid})
    if not user: return []
    fav_titles = user.get("favorites", [])
    if not fav_titles: return []
    pipeline = [{"$match": {"title": {"$in": fav_titles}}}, {"$sort": {"created_at": -1}}, {"$group": {"_id": "$title", "photo_id": {"$first": "$photo_id"}, "clicks": {"$sum": "$clicks"}, "views": {"$sum": "$views"}, "year": {"$first": "$year"}, "categories": {"$first": "$categories"}, "files": {"$push": {"id": {"$toString": "$_id"}, "quality": {"$ifNull": ["$quality", "Main"]}}}}}]
    movies = await db.movies.aggregate(pipeline).to_list(len(fav_titles))
    for m in movies:
        m["title"] = m["_id"]  # 🚠 ফিক্স: গ্রুপ-আইডের দেখা টাইটেল "title"-এ কপী — নইলে ফেভারিট কার্ডে "undefined" দেখায়
        m["is_adult"] = is_adult_movie(m)
        m["files"] = sort_series_files(m["files"])  # 🎬 এপিসোড ন্যাচারাল সর্ট
    await attach_series_tags(movies)  # 🏷️ NEW/END ট্যাগ এমবেড
    return movies

class FavModel(BaseModel):
    uid: int; title: str; initData: str

@app.post("/api/fav/toggle")
async def toggle_fav(data: FavModel):
    if not validate_tg_data(data.initData): return {"isFav": False}
    user = await db.users.find_one({"user_id": data.uid})
    favs = user.get("favorites", []) if user else []
    if data.title in favs: await db.users.update_one({"user_id": data.uid}, {"$pull": {"favorites": data.title}}); return {"isFav": False}
    else: await db.users.update_one({"user_id": data.uid}, {"$push": {"favorites": data.title}}); return {"isFav": True}

class PaymentModel(BaseModel):
    uid: int; method: str; trx_id: str; days: int; price: int; initData: str

@app.post("/api/payment/submit")
async def submit_payment(data: PaymentModel):
    if not validate_tg_data(data.initData): return {"ok": False}
    if await db.payments.find_one({"trx_id": data.trx_id}): return {"ok": False, "msg": "TrxID used!"}
    res = await db.payments.insert_one({"user_id": data.uid, "method": data.method, "trx_id": data.trx_id, "amount": data.price, "days": data.days, "status": "pending", "created_at": datetime.datetime.utcnow()})  # 📊 created_at — লাইভ-স্ট্যাটের VIP কাউন্ট
    try:
        builder = InlineKeyboardBuilder()
        builder.button(text="✅ Approve", callback_data=f"trx_approve_{res.inserted_id}")
        builder.button(text="❌ Reject", callback_data=f"trx_reject_{res.inserted_id}")
        await bot.send_message(OWNER_ID, f"💰 <b>Payment!</b>\n👤 <code>{data.uid}</code>\n🏦 {data.method.upper()}\n🧾 <code>{data.trx_id}</code>\n💵 {data.price} BDT", parse_mode="HTML", reply_markup=builder.as_markup())
    except: pass
    return {"ok": True}

# ==========================================
# 10.5 Web App Engagement APIs — ❤️ লাইক / 🗳️ রেটিং পোল / 📤 শেয়ার / 💾 সেভ লেটার
# সব কী মুভির টাইটেল দিয়ে — একই মুভির সব পার্ট একই লাইক/পোল শেয়ার করে
# ক্লায়েন্টের পাঠানো uid-এর ওপর ভরসা না করে initData থেকে আসল ইউজার বের করা হয়
# ==========================================
def tg_user_from_init(init_data: str):
    """🪪 initData থেকে (user_id, first_name) বের করা — ভুয়া uid দিয়ে স্প্যাম আটকাতে"""
    try:
        parsed = dict(urllib.parse.parse_qsl(init_data or ""))
        u = json.loads(parsed.get("user", "{}"))
        return int(u.get("id") or 0), (u.get("first_name") or "User")
    except Exception:
        return 0, "User"

async def movie_title_by_id(movie_id: str):
    try:
        doc = await db.movies.find_one({"_id": ObjectId(movie_id)}, {"title": 1})
        return doc["title"] if doc else None
    except Exception:
        return None

# ✅ ডিটেইলস পেজ API: মুভি (গ্রুপ করা) + লাইক/ডাউনলোড/ভোট/শেয়ার স্ট্যাট + ইউজারের liked/saved অবস্থা
@app.get("/api/web/details/{movie_id}")
async def web_details(movie_id: str, uid: int = 0):
    try:
        movie = await db.movies.find_one({"_id": ObjectId(movie_id)})
        if not movie: return {"movie": None}
        pipeline = [
            {"$match": {"title": movie["title"]}}, {"$sort": {"created_at": -1}},
            {"$group": {"_id": "$title", "photo_id": {"$first": "$photo_id"}, "clicks": {"$sum": "$clicks"}, "views": {"$sum": "$views"}, "created_at": {"$max": "$created_at"}, "year": {"$first": "$year"}, "categories": {"$first": "$categories"}, "new_ep_at": {"$max": "$new_ep_at"}, "files": {"$push": {"id": {"$toString": "$_id"}, "quality": {"$ifNull": ["$quality", "Main"]}}}}}
        ]
        rows = await db.movies.aggregate(pipeline).to_list(1)
        if not rows: return {"movie": None}
        m = rows[0]; m["title"] = m["_id"]; m["is_adult"] = is_adult_movie(m)
        m["files"] = sort_series_files(m["files"])  # 🎬 এপিসোড ন্যাচারাল সর্ট
        m["auto_new_first"] = _auto_new_first(m.pop("new_ep_at", None))  # 🎞 নতুন EP-তে ২৪ ঘণ্টার অটো-উল্টানো ফ্ল্যাগ
        for f in m["files"]: f["is_unlocked"] = False
        if uid != 0:
            time_limit = datetime.datetime.utcnow() - datetime.timedelta(hours=24)
            unlocked_ids = []
            async for u in db.user_unlocks.find({"user_id": uid, "unlocked_at": {"$gt": time_limit}}):
                unlocked_ids.append(u["movie_id"])
            # 🛠 ফিক্স (মালিকের স্ক্রিনশট-১ — "আনলক করেও আবার লক দেখায়"): পারমানেন্ট আনলকও
            #    (প্রতি-কোয়ালিটি unlocked_files + সব-আনলক unlocked_movies) এখানেই দেখাবে —
            #    নাহলে আনলক করা 480p মুভি-পেজে আবার ঢুকলে লক দেখাত
            # 🛠 ফিক্স: প্রতি-কোয়ালিটি (unlocked_files) + সব-আনলক (unlocked_movies) এখানেই দেখাবে —
            #    🔓 ২৪-ঘণ্টা নিয়ম: মেয়াদ-উত্তীর্ণ আনলক আর দেখাবে না (আবার লক)
            _udoc = await db.users.find_one({"user_id": uid}, {"unlocked_files": 1, "unlocked_movies": 1, "unlocked_files_at": 1, "unlocked_movies_at": 1, "vip_until": 1}) or {}
            _af, _am = _active_unlocks(_udoc)
            unlocked_ids += list(_af) + list(_am)
            # 👑 VIP = সব কোয়ালিটি সবসময় আনলকড (মেয়াদ শেষ হলে নিজে থেকেই আবার লক)
            if bool(_udoc.get("vip_until") and _udoc.get("vip_until") > datetime.datetime.utcnow()):
                for f in m["files"]: f["is_unlocked"] = True
            else:
                for f in m["files"]: f["is_unlocked"] = f["id"] in unlocked_ids
        await attach_series_tags([m])  # 🏷️ NEW/END ট্যাগ এমবেড
        title = m["_id"]
        ldoc = await db.movie_likes.find_one({"key": title})
        likes = len(ldoc.get("users", [])) if ldoc else 0
        liked = (uid != 0 and ldoc is not None and uid in ldoc.get("users", []))
        sdoc = await db.movie_shares.find_one({"key": title})
        shares = sdoc.get("count", 0) if sdoc else 0
        votes_count = await db.votes.count_documents({"title": title})
        saved = False
        if uid != 0:
            u = await db.users.find_one({"user_id": uid}, {"saved": 1})
            saved = bool(u and title in u.get("saved", []))
        return {"movie": m, "likes": likes, "liked": liked, "downloads": m.get("clicks", 0), "views": m.get("views", 0), "shares": shares, "votes_count": votes_count, "saved": saved}
    except Exception as e:
        print(f"web details error: {e}")
        return {"movie": None}

class MovieActionModel(BaseModel):
    movie_id: str; initData: str; gate_id: str = ""  # 🆕 gate_id — সব-আনলক অ্যাডে সার্ভার-গেট যাচাই (১১শ রাউন্ড)

# ==========================================
# 🎬 মালিকের ১০ম রাউন্ড — মুভি আনলক-সিস্টেম API:
# প্রতি মুভি/সিরিজে "৪টা অ্যাড দেখে সব কোয়ালিটি আনলক (X/৪)" বা "৩০ কয়েন সব কোয়ালিটি";
# VIP সবসময় আনলকড; আনলক পারমানেন্ট (user.unlocked_movies — আবার অ্যাড দেখতে হবে না)
# ==========================================
def _active_unlocks(u: dict):
    """🔓 ২৪-ঘণ্টা আনলক-নিয়ম (মালিকের হুকুম): বিজ্ঞাপন/কয়েন/শেয়ার দিয়ে আনলক করা কোয়ালিটি
    ২৪ ঘণ্টা পর্যন্ত ফ্রি — ২৪ ঘণ্টা পর আবার লক। রিটার্ন: (active_files, active_movies) সেট।
    টাইমস্ট্যাম্পহীন পুরনো এন্ট্রি অ্যাক্টিভ ধরা হয় (worker পরের চেকে টাইমস্ট্যাম্প বসিয়ে দেয়)।"""
    now = datetime.datetime.utcnow()
    def _fresh(ids, at_map):
        out = set()
        for x in (ids or []):
            k = str(x)
            ts = (at_map or {}).get(k)
            if ts is None:
                out.add(k); continue
            try:
                if now - ts < datetime.timedelta(hours=UNLOCK_TTL_HOURS): out.add(k)
            except Exception:
                out.add(k)
        return out
    return _fresh(u.get("unlocked_files"), u.get("unlocked_files_at")), _fresh(u.get("unlocked_movies"), u.get("unlocked_movies_at"))

async def unlock_save(user_id: int, kind: str, movie_id: str):
    """🔓 আনলক-সেভ (২৪ ঘণ্টা নিয়ম): kind='file' → প্রতি-কোয়ালিটি, 'movie' → সব-কোয়ালিটি।
    unlocked_* অ্যারে + unlocked_*_at টাইমস্ট্যাম্প দুটোই সেভ — পড়ার সময় ২৪ ঘণ্টার ভিতরেরটাই গোনা হয়।"""
    try:
        arr = "unlocked_files" if kind == "file" else "unlocked_movies"
        at = "unlocked_files_at" if kind == "file" else "unlocked_movies_at"
        await db.users.update_one({"user_id": user_id},
                                  {"$addToSet": {arr: movie_id}, "$set": {f"{at}.{movie_id}": datetime.datetime.utcnow()}}, upsert=True)
    except Exception as e:
        print(f"unlock_save error: {e}")

def _unlock_target(m) -> int:
    """এই মুভি/সিরিজে সব-কোয়ালিটি-আনলকে কতটা অ্যাড লাগবে — অ্যাডমিন-সেট ads_required, না থাকলে ডিফল্ট ৪"""
    try: return max(1, int(m.get("ads_required") or 0) or DEFAULT_UNLOCK_ADS)
    except Exception: return DEFAULT_UNLOCK_ADS

@app.post("/api/web/unlock/status")
async def unlock_status(d: MovieActionModel):
    """🔓 মুভি-পেজ খুললেই আনলক-অবস্থা: কতটা অ্যাড দেখা হয়েছে, আনলক হয়েছে কি না, ব্যালেন্স"""
    try:
        wuid, _ = tg_user_from_init(d.initData)
        if not wuid or not validate_tg_data(d.initData): return {"ok": False}
        m = await db.movies.find_one({"_id": ObjectId(d.movie_id)}, {"title": 1, "ads_required": 1, "ads_unlock": 1})
        if not m: return {"ok": False}
        u = await db.users.find_one({"user_id": wuid}) or {}
        is_vip = bool(u.get("vip_until") and u.get("vip_until") > datetime.datetime.utcnow())
        target = _unlock_target(m)
        aw = (u.get("ad_watch") or {}).get(str(d.movie_id)) or {}
        _af, _am = _active_unlocks(u)  # 🔓 ২৪-ঘণ্টা নিয়ম
        unlocked = bool(d.movie_id in _am)
        # 🔓 মেয়াদ-উত্তীর্ণ (২৪ ঘণ্টা পার) আনলকের প্রগ্রেসও অটো-রিসেট — আবার অ্যাড দেখে আনলক
        if not unlocked and not is_vip and int(aw.get("n", 0) or 0) >= target:
            try:
                await db.users.update_one({"user_id": wuid, f"ad_watch.{d.movie_id}.n": {"$gte": target}},
                                          {"$set": {f"ad_watch.{d.movie_id}": {"n": 0, "last": datetime.datetime.utcnow()}},
                                           "$pull": {"unlocked_movies": d.movie_id},
                                           "$unset": {f"unlocked_movies_at.{d.movie_id}": ""}})
                aw = {"n": 0}
            except Exception:
                pass
        # 🆕 মালিকের ১১শ রাউন্ড: আনলক-কার্ড কন্ডিশনাল রেন্ডারের ডাটা — ৩+ কোয়ালিটিতে অ্যাডস-অপশন অটো,
        # ১-২ তে শুধু প্রতি-কোয়ালিটি কয়েন (ads_unlock সুইচ থাকলে ম্যানুয়াল নিয়ম ফাইনাল)
        qcount = await db.movies.count_documents({"title": m.get("title")})
        cq = int(await get_setting("coin_per_quality", 10))
        return {"ok": True, "unlocked": unlocked or is_vip, "vip": is_vip,
                "n": int(aw.get("n", 0) or 0), "target": target,
                "coins": u.get("coins", 0), "price": UNLOCK_COINS_PRICE,
                "qcount": max(1, qcount), "all_price": cq * max(1, qcount),
                "ads_allowed": _ads_allowed_for(m, qcount), "title": m.get("title", "")}
    except Exception as e:
        print(f"unlock status error: {e}")
        return {"ok": False}

@app.post("/api/web/unlock/ad")
async def unlock_ad(d: MovieActionModel):
    """📺 একটা অ্যাড (১০ সেকেন্ড) দেখা শেষ → প্রগ্রেস +১; টার্গেট পূর্ণ হলে সব কোয়ালিটি পারমানেন্ট আনলক।
    সার্ভার-প্রহরী: পরপর দুই কাউন্টের ফাঁক ন্যূনতম ৯ সেকেন্ড (১০-সেকেন্ড নিয়ম কাটানো যাবে না)"""
    try:
        wuid, _ = tg_user_from_init(d.initData)
        if not wuid or not validate_tg_data(d.initData): return {"ok": False, "msg": "auth"}
        m = await db.movies.find_one({"_id": ObjectId(d.movie_id)}, {"ads_required": 1, "title": 1})
        if not m: return {"ok": False, "msg": "nomovie"}
        u = await db.users.find_one({"user_id": wuid}) or {}
        is_vip = bool(u.get("vip_until") and u.get("vip_until") > datetime.datetime.utcnow())
        target = _unlock_target(m)
        _af, _am = _active_unlocks(u)  # 🔓 ২৪-ঘণ্টা নিয়ম
        if is_vip or (d.movie_id in _am):
            return {"ok": True, "unlocked": True, "n": target, "target": target}
        now = datetime.datetime.utcnow()
        # 🆕 ২১শ রাউন্ড (মালিকের স্ক্রিনশট-৩ হুকুম — পুরনো "ক্লিকেই কাউন্ট" বাতিল):
        # ক্লায়েন্ট এখন **অ্যাড পুরো দেখা শেষ হলেই** এই রুটে কাউন্ট পাঠায়।
        # • gate_id দিলে (ডাইরেক্ট লিঙ্ক) → ভেরিফাইড গেট-যাচাই বাধ্যতামূলক — সময় পুরো না দেখে
        #   ভুয়া কাউন্ট অসম্ভব; • gate_id না দিলে (মনিটেক rewarded SDK) → SDK-প্রমিস-ই প্রমাণ।
        if d.gate_id:
            try: _gid = ObjectId(d.gate_id)
            except Exception: return {"ok": False, "msg": "gate"}
            _g = await db.ad_gates.find_one({"_id": _gid, "uid": wuid, "movie_id": d.movie_id,
                                             "flow": "unlock_all", "status": {"$in": ["verified", "consumed"]}})
            if not _g: return {"ok": False, "msg": "gate"}
        aw = (u.get("ad_watch") or {}).get(str(d.movie_id)) or {"n": 0}
        last = aw.get("last")
        if last:
            try:
                gap = (now - last).total_seconds()
                if gap < UNLOCK_AD_MIN_GAP:
                    return {"ok": False, "msg": "wait", "remain": int(UNLOCK_AD_MIN_GAP - gap) + 1}
            except Exception: pass
        new_n = int(aw.get("n", 0) or 0) + 1
        unlocked = new_n >= target
        upd: dict = {"$set": {f"ad_watch.{d.movie_id}": {"n": new_n, "last": now}}}
        await db.users.update_one({"user_id": wuid}, upd)
        if unlocked: await unlock_save(wuid, "movie", d.movie_id)  # 🔓 আনলক ২৪ ঘণ্টা
        # 🛠 ম্যানেজমেন্ট-রেকর্ড: কে কোন মুভিতে কত-তম অ্যাড দেখলো (৪/৪ হলে সম্পন্ন-মার্ক)
        await stat_event("unlock_ad", wuid, detail=f"{(m.get('title') or '')} — অ্যাড {new_n}/{target}" + (" ✅ আনলক সম্পন্ন" if unlocked else ""))  # 📊 ১১শ রাউন্ড লাইভ-স্ট্যাট
        return {"ok": True, "n": new_n, "target": target, "unlocked": unlocked}
    except Exception as e:
        print(f"unlock ad error: {e}")
        return {"ok": False, "msg": "error"}

@app.post("/api/web/unlock/coins")
async def unlock_coins(d: MovieActionModel):
    """🪙 সব-কোয়ালিটি কয়েন-আনলক — 🆕 ১১শ রাউন্ড: দাম এখন ডাইনামিক (প্রতি কোয়ালিটি coin_per_quality,
    অ্যাডমিন-কন্ট্রোলড; ১ কোয়ালিটি = ১০, ২ কোয়ালিটি = ২০...) — অ্যাটমিক (ব্যালেন্স কম থাকলে আনলকও হবে না)"""
    try:
        wuid, _ = tg_user_from_init(d.initData)
        if not wuid or not validate_tg_data(d.initData): return {"ok": False, "msg": "auth"}
        m = await db.movies.find_one({"_id": ObjectId(d.movie_id)}, {"title": 1})
        if not m: return {"ok": False, "msg": "nomovie"}
        u = await db.users.find_one({"user_id": wuid}) or {}
        _af, _am = _active_unlocks(u)  # 🔓 ২৪-ঘণ্টা নিয়ম
        if bool(u.get("vip_until") and u.get("vip_until") > datetime.datetime.utcnow()):
            return {"ok": True, "coins": u.get("coins", 0), "already": True, "vip": True}  # 👑 VIP = সব আনলকড, কয়েন কাটবে না
        if d.movie_id in _am: return {"ok": True, "coins": u.get("coins", 0), "already": True}
        # 💳 অ্যাটমিক কাট: কয়েন যথেষ্ট না থাকলে আনলকও হবে না (রেস-প্রুফ)
        qcount = await db.movies.count_documents({"title": m.get("title")})
        cq = int(await get_setting("coin_per_quality", 10))
        _price = cq * max(1, qcount)
        res = await db.users.update_one({"user_id": wuid, "coins": {"$gte": _price}},
                                        {"$inc": {"coins": -_price}})
        if res.modified_count != 1: return {"ok": False, "msg": "coins", "price": _price}
        await unlock_save(wuid, "movie", d.movie_id)  # 🔓 আনলক ২৪ ঘণ্টা
        u2 = await db.users.find_one({"user_id": wuid})
        # 🛠 ম্যানেজমেন্ট-রেকর্ড: কে কোন মুভির কোয়ালিটি-আনলকে কত কয়েন খরচ করলো
        await stat_event("coin_unlock_all", wuid, detail=f"{(m.get('title') or '')} ({max(1, qcount)} কোয়ালিটি)", coins=_price)
        return {"ok": True, "coins": u2.get("coins", 0), "price": _price}
    except Exception as e:
        print(f"unlock coins error: {e}")
        return {"ok": False, "msg": "error"}

# ==========================================
# 🆕 মালিকের ১১শ রাউন্ড — প্রতি-কোয়ালিটি আনলক + দুই আলাদা অ্যাড-গেট + শেয়ার-আনলক +
# বিজ্ঞাপন-দেখে-কয়েন + লাইভ-স্ট্যাট। মালিকের নিয়ম (স্ক্রিনশট-২/৩/৬/৭/৮):
# • ১-২ কোয়ালিটির মুভিতে অ্যাডস-অপশন দেখাবে না — শুধু কয়েন (প্রতি কোয়ালিটি ১০, অ্যাডমিন-কন্ট্রোলড) + বন্ধু-আনলক
# • ৩+ কোয়ালিটি হলে অ্যাডস-অপশন অটো-অন; অ্যাডমিন মুভি-এডিটের সুইচে ম্যানুয়ালি চালু/বন্ধ করতে পারবেন (ads_unlock)
# • মনিটেক (rewarded interstitial) আর ডাইরেক্ট-লিঙ্ক — দুইটা আলাদা গেট + আলাদা সুইচ;
#   মনিটেকের ভেতরে কোড (show_<zone>()) আর ডাইরেক্ট লিঙ্ক একসাথে রোটেশনে ঘোরে, যত খুশি এন্ট্রি
# • বন্ধু-আনলক: শুধু নতুন বন্ধুতে আনলক; পুরনো বন্ধু ক্লিক করলে ইনভাইটারকে বার্তা — কেউ পয়েন্ট পায় না
# • কয়েন-সেকশনে "বিজ্ঞাপন দেখে কয়েন": +৫ কয়েন প্রতিবার, দিনে ৩ বার, তারপর ১২ ঘণ্টা কুলডাউন
# ==========================================

_stat_cleanup_ts = 0.0
async def stat_event(kind: str, uid: int = 0, detail: str = "", coins: int = 0):
    """📊 লাইভ-স্ট্যাট ইভেন্ট (adcoin / coin_unlock_file / coin_unlock_all / unlock_ad /
    file_unlock_ad / share_unlock)। day-key ডক → ডেইলি বক্স আজকের, সাপ্তাহিক বক্স শেষ ৭ দিনের
    যোগফল; ৭ দিন পর হলে ডকুমেন্ট অটো-ক্লিন — স্ট্যাট নিজে নিজে ফ্রেশ হয়।
    🛠 মালিকের নতুন ম্যানেজমেন্ট-ট্যাবের জন্য: ইভেন্টে এখন **detail** (কোন মুভি/প্ল্যান/বন্ধু),
    **coins** (কত কয়েন পেলো/খরচ করলো) আর ইউজারের নাম+ইউজারনেমের স্ন্যাপশট-ও সেভ হয় —
    প্যানেলের 'ম্যানেজমেন্ট' ট্যাবে ১ দিন / ৭ দিন রেকর্ড এখান থেকেই আসে (কাউন্ট আগের মতোই)।"""
    global _stat_cleanup_ts
    try:
        now = datetime.datetime.utcnow()
        doc = {"kind": kind, "uid": uid, "detail": str(detail or ""), "coins": int(coins or 0),
               "day": now.strftime("%Y-%m-%d"), "at": now}
        if uid:
            try:
                _u = await db.users.find_one({"user_id": int(uid)}, {"first_name": 1, "username": 1})
                doc["name"] = str((_u or {}).get("first_name") or "").strip() or "User"
                doc["username"] = str((_u or {}).get("username") or "").strip()
            except Exception:
                doc["name"], doc["username"] = "User", ""
        await db.stat_events.insert_one(doc)
        ts = now.timestamp()
        if ts - _stat_cleanup_ts > 3600:
            _stat_cleanup_ts = ts
            await db.stat_events.delete_many({"at": {"$lt": now - datetime.timedelta(days=7)}})
            await db.share_unlocks.delete_many({"created_at": {"$lt": now - datetime.timedelta(days=7)}})
    except Exception: pass

async def monetag_get_cfg():
    """📺 মনিটেক কনফিগ রিডার: {enabled: bool, entries: [{type:'code'|'link', value, added_at}]}"""
    try:
        cfg = await db.settings.find_one({"id": "monetag_ads"})
        if not cfg: return {"enabled": False, "entries": []}
        return {"enabled": bool(cfg.get("enabled")), "entries": list(cfg.get("entries") or [])}
    except Exception:
        return {"enabled": False, "entries": []}

def _monetag_script_tag(value: str) -> str:
    """মনিটেক কোড-এন্ট্রি থেকে SDK <script> ট্যাগ: মালিক পুরো ট্যাগ পেস্ট করলে হুবহু সেটাই,
    শুধু জোন-নম্বর বা show_10919497-ধরনের কোড দিলে স্ট্যান্ডার্ড MiniApp SDK ট্যাগ বানিয়ে দেয়।"""
    v = (value or "").strip()
    if "<script" in v.lower(): return v
    m = re.search(r"(\d{6,})", v)
    if not m: return ""
    zone = m.group(1)
    return f"<script src='//fpyf8.top/sdk.js' data-zone='{zone}' data-sdk='show_{zone}'></script>"

def _ads_allowed_for(m: dict, qcount: int) -> bool:
    """🔓 অ্যাডস-আনলক অপশন দেখাবে কি না: ৩+ কোয়ালিটিতে অটো-অন, ১-২ তে অফ;
    অ্যাডমিনের ম্যানুয়াল সুইচ (movie.ads_unlock: True/False) থাকলে সেটাই ফাইনাল"""
    mv = m.get("ads_unlock", None)
    if mv is True: return True
    if mv is False: return False
    return qcount >= 3

async def _unlock_ctx(movie_id: str, uid: int):
    """প্রতি-কোয়ালিটি মোডাল + সব-আনলক কার্ড দুটোরই কমন-স্টেট"""
    m = await db.movies.find_one({"_id": ObjectId(movie_id)}, {"title": 1, "ads_required": 1, "ads_unlock": 1})
    if not m: return None
    u = await db.users.find_one({"user_id": uid}) or {}
    now = datetime.datetime.utcnow()
    is_vip = bool(u.get("vip_until") and u.get("vip_until") > now)
    qcount = await db.movies.count_documents({"title": m.get("title")})
    cq = int(await get_setting("coin_per_quality", 10))
    aw = (u.get("ad_watch") or {}).get(str(movie_id)) or {}
    mt = await monetag_get_cfg()
    _entries = mt.get("entries") or []
    _af, _am = _active_unlocks(u)  # 🔓 ২৪-ঘণ্টা নিয়ম
    return {
        "file_unlocked": bool(movie_id in _af),
        "all_unlocked": bool(movie_id in _am),
        "vip": is_vip, "coins": int(u.get("coins", 0) or 0),
        "price": cq, "all_price": cq * max(1, qcount), "qcount": max(1, qcount),
        "ads_allowed": _ads_allowed_for(m, qcount),
        "n": int(aw.get("n", 0) or 0), "target": _unlock_target(m),
        "monetag": {"enabled": bool(mt.get("enabled")),
                    "codes": sum(1 for e in _entries if e.get("type") == "code"),
                    "links": sum(1 for e in _entries if e.get("type") == "link")},
        "direct": {"enabled": bool(await get_setting("direct_ads_enabled", True))},
        "title": m.get("title", "")}

class FileAdModel(BaseModel):
    movie_id: str; initData: str; kind: str = "monetag"; gate_id: str = ""

@app.post("/api/web/unlock/file/status")
async def unlock_file_status(d: MovieActionModel):
    """🔓 কোয়ালিটি ক্লিক করলে আনলক-মোডালের স্টেট: এই ফাইল আনলকড কি না + কোন কোন অপশন দেখাবে"""
    try:
        wuid, _ = tg_user_from_init(d.initData)
        if not wuid or not validate_tg_data(d.initData): return {"ok": False}
        ctx = await _unlock_ctx(d.movie_id, wuid)
        if not ctx: return {"ok": False, "msg": "nomovie"}
        return {"ok": True, **ctx}
    except Exception as e:
        print(f"unlock file status error: {e}"); return {"ok": False}

@app.post("/api/web/unlock/file/coins")
async def unlock_file_coins(d: MovieActionModel):
    """🪙 প্রতি-কোয়ালিটি কয়েন-আনলক (অ্যাটমিক): coin_per_quality কাটে → unlocked_files-এ এই ফাইল"""
    try:
        wuid, _ = tg_user_from_init(d.initData)
        if not wuid or not validate_tg_data(d.initData): return {"ok": False, "msg": "auth"}
        _fm = await db.movies.find_one({"_id": ObjectId(d.movie_id)}, {"title": 1})
        if not _fm: return {"ok": False, "msg": "nomovie"}
        u = await db.users.find_one({"user_id": wuid}) or {}
        _af, _am = _active_unlocks(u)  # 🔓 ২৪-ঘণ্টা নিয়ম
        if bool(u.get("vip_until") and u.get("vip_until") > datetime.datetime.utcnow()):
            return {"ok": True, "coins": u.get("coins", 0), "already": True, "vip": True}  # 👑 VIP = সব আনলকড
        if d.movie_id in _af or d.movie_id in _am: return {"ok": True, "coins": u.get("coins", 0), "already": True}
        cq = int(await get_setting("coin_per_quality", 10))
        res = await db.users.update_one({"user_id": wuid, "coins": {"$gte": cq}},
                                        {"$inc": {"coins": -cq}})
        if res.modified_count != 1: return {"ok": False, "msg": "coins", "price": cq}
        await unlock_save(wuid, "file", d.movie_id)  # 🔓 আনলক ২৪ ঘণ্টা
        u2 = await db.users.find_one({"user_id": wuid})
        # 🛠 ম্যানেজমেন্ট-রেকর্ড: প্রতি-কোয়ালিটি কয়েন-খরচেও মুভি + খরচ সেভ হবে
        await stat_event("coin_unlock_file", wuid, detail=str(_fm.get("title") or ""), coins=cq)
        return {"ok": True, "coins": u2.get("coins", 0), "price": cq}
    except Exception as e:
        print(f"unlock file coins error: {e}"); return {"ok": False, "msg": "error"}

@app.post("/api/web/unlock/file/ad")
async def unlock_file_ad(d: FileAdModel):
    """📺 প্রতি-কোয়ালিটি অ্যাড-আনলক:
    • kind='monetag' → rewarded-interstitial (SDK-প্রমিস = পুরো অ্যাড দেখা নিশ্চিত) → সরাসরি আনলক;
      স্প্যাম-প্রহরী: পরপর দুই কাউন্টে ন্যূনতম ৮ সেকেন্ড ফাঁক
    • kind='direct' → /api/ad/start (flow=file_unlock) এর ভেরিফাইড গেট লাগবেই — ১০ সেকেন্ড
      away-টাইম সার্ভার-যাচাই (বিকন-হিসাব), টাইমার-চালাকি কাজ করবে না"""
    try:
        wuid, _ = tg_user_from_init(d.initData)
        if not wuid or not validate_tg_data(d.initData): return {"ok": False, "msg": "auth"}
        _fm = await db.movies.find_one({"_id": ObjectId(d.movie_id)}, {"title": 1})
        if not _fm: return {"ok": False, "msg": "nomovie"}
        u = await db.users.find_one({"user_id": wuid}) or {}
        _af, _am = _active_unlocks(u)  # 🔓 ২৪-ঘণ্টা নিয়ম
        if d.movie_id in _af or d.movie_id in _am: return {"ok": True, "already": True}
        now = datetime.datetime.utcnow()
        if str(d.kind) == "direct":
            try: gid = ObjectId(d.gate_id)
            except Exception: return {"ok": False, "msg": "gate"}
            # 🛠 ফিক্স: verified বা consumed দুটোই মান্য — consumed মানে গেটটা ভেরিফাই হয়ে ডেলিভারিতে খরচ হয়েছে;
            #   রিলোড/নেটওয়ার্ক-রিট্রাইয়ে ডেলিভারির পরে আনলক-সেভের কল এলেও কোয়ালিটির তালা খুলে যাবে (হারাবে না)
            g = await db.ad_gates.find_one({"_id": gid, "uid": wuid, "movie_id": d.movie_id,
                                            "flow": "file_unlock", "status": {"$in": ["verified", "consumed"]}})
            if not g: return {"ok": False, "msg": "gate"}
        else:
            last = (u.get("file_ad_watch") or {}).get(str(d.movie_id))
            if last:
                try:
                    gap = (now - last).total_seconds()
                    if gap < 8: return {"ok": False, "msg": "wait", "remain": int(8 - gap) + 1}
                except Exception: pass
        await unlock_save(wuid, "file", d.movie_id)  # 🔓 আনলক ২৪ ঘণ্টা
        await db.users.update_one({"user_id": wuid}, {"$set": {f"file_ad_watch.{d.movie_id}": now}})
        await stat_event("file_unlock_ad", wuid, detail=str(_fm.get("title") or ""))
        return {"ok": True}
    except Exception as e:
        print(f"unlock file ad error: {e}"); return {"ok": False, "msg": "error"}

class ShareStartModel(BaseModel):
    movie_id: str; initData: str

@app.post("/api/web/unlock/share/start")
async def unlock_share_start(d: ShareStartModel):
    """👥 'বন্ধুকে শেয়ার করে ফ্রি আনলক' লিঙ্ক: ?start=shu_<token> — নতুন বন্ধু জয়েন + ওয়াচ-নাও
    (মুভি-পেজ) খুললেই ইনভাইটারের এই কোয়ালিটি আনলক। ৪৮ ঘণ্টা ভ্যালিড, এক লিঙ্কে এক বন্ধু।"""
    try:
        wuid, _ = tg_user_from_init(d.initData)
        if not wuid or not validate_tg_data(d.initData): return {"ok": False, "msg": "auth"}
        if not await db.movies.find_one({"_id": ObjectId(d.movie_id)}, {"_id": 1}): return {"ok": False, "msg": "nomovie"}
        token = secrets.token_hex(6)
        await db.share_unlocks.insert_one({"token": token, "inviter": wuid, "movie_id": d.movie_id,
                                           "created_at": datetime.datetime.utcnow(), "claimed": False, "invited": None})
        return {"ok": True, "link": f"https://t.me/{BOT_USERNAME}?start=shu_{token}"}
    except Exception as e:
        print(f"share start error: {e}"); return {"ok": False, "msg": "error"}

@app.post("/api/web/unlock/share/claim")
async def unlock_share_claim(d: MovieActionModel):
    """✅ নতুন বন্ধু মুভি-পেজ খুললেই ক্লেইম: ইনভাইটারের unlocked_files-এ কোয়ালিটি যোগ + বটে খবর।
    কেউ কোনো পয়েন্ট/কয়েন পায় না (মালিকের নিয়ম — এটা রেফার-রিওয়ার্ড নয়, শুধু আনলক)।"""
    try:
        wuid, _ = tg_user_from_init(d.initData)
        if not wuid or not validate_tg_data(d.initData): return {"ok": False}
        doc = await db.share_unlocks.find_one_and_update(
            {"invited": wuid, "movie_id": d.movie_id, "claimed": {"$ne": True}},
            {"$set": {"claimed": True, "claimed_at": datetime.datetime.utcnow()}})
        if not doc: return {"ok": True, "claimed": False}
        inviter = int(doc.get("inviter") or 0)
        if inviter and inviter != wuid:
            await unlock_save(inviter, "file", d.movie_id)  # 🔓 আনলক ২৪ ঘণ্টা
            await stat_event("share_unlock", inviter)
            m = await db.movies.find_one({"_id": ObjectId(d.movie_id)}, {"title": 1, "quality": 1})
            try:
                await bot.send_message(inviter,
                    f"🎉 <b>ফ্রি আনলক হয়ে গেছে!</b>\n\n👥 আপনার বন্ধু জয়েন করে দেখা শুরু করেছে —\n"
                    f"🎬 <b>{(m or {}).get('title') or 'মুভি'}</b> — <b>Download {(m or {}).get('quality') or 'HD'}</b> এখন <b>আনলকড</b> ✅\n"
                    f"👇 মিনি-অ্যাপে গিয়ে সরাসরি ডাউনলোড করুন!",
                    parse_mode="HTML")
            except Exception: pass
        return {"ok": True, "claimed": True}
    except Exception as e:
        print(f"share claim error: {e}"); return {"ok": False}

@app.post("/api/web/ads/monetag")
async def web_monetag_ads(d: dict = Body(...)):
    """📺 মিনি-অ্যাপের মনিটেক-গেট কনফিগ: চালু কি না + SDK script-ট্যাগগুলো (কোড-এন্ট্রি) +
    ডাইরেক্ট লিঙ্কগুলো — JS রোটেশনে র‍্যান্ডমলি যেকোনো একটা চালায়"""
    try:
        _init = str(d.get("initData") or "")
        wuid, _ = tg_user_from_init(_init)
        if not wuid or not validate_tg_data(_init): return {"ok": False}
        cfg = await monetag_get_cfg()
        codes, links = [], []
        for e in (cfg.get("entries") or []):
            if e.get("type") == "code":
                tag = _monetag_script_tag(e.get("value") or "")
                zm = re.search(r"show_(\d+)", tag)
                if zm: codes.append({"zone": zm.group(1), "tag": tag})
            elif e.get("type") == "link":
                v = str(e.get("value") or "").strip()
                if v.startswith(("http://", "https://")): links.append(v)
        return {"ok": True, "enabled": bool(cfg.get("enabled")), "codes": codes, "links": links,
                "direct_enabled": bool(await get_setting("direct_ads_enabled", True))}
    except Exception as e:
        print(f"monetag ads error: {e}"); return {"ok": False}

async def _adcoin_state(uid: int):
    """💰 বিজ্ঞাপন-দেখে-কয়েন স্টেট: reward / দিনের লিমিট / আজকের কাউন্ট / কুলডাউন হিসাব"""
    reward = int(await get_setting("adcoin_reward", 5))
    daily = int(await get_setting("adcoin_daily", 3))
    cd_h = int(await get_setting("adcoin_cooldown_h", 12))
    now = datetime.datetime.utcnow()
    today = now.strftime("%Y-%m-%d")
    u = await db.users.find_one({"user_id": uid}, {"adcoins": 1}) or {}
    st = u.get("adcoins") or {}
    n = int(st.get("n", 0) or 0) if st.get("day") == today else 0
    last = st.get("last") if st.get("day") == today else None
    cooldown_h = 0
    cd_until_ms = 0
    if n >= daily and last:
        cd_until = last + datetime.timedelta(hours=cd_h)
        if now >= cd_until: n = 0  # কুলডাউন শেষ → আবার ফ্রেশ ৩ বার
        else:
            cooldown_h = max(1, int((cd_until - now).total_seconds() // 3600) + 1)
            # 🆕 ১৬শ রাউন্ড: লাইভ কাউন্টডাউনের জন্য শেষ-হওয়ার টাইমস্ট্যাম্প (unix ms)
            cd_until_ms = int(cd_until.timestamp() * 1000)
    return {"reward": reward, "daily": daily, "n": n, "can": n < daily, "cooldown_h": cooldown_h, "cd_until_ms": cd_until_ms}

@app.post("/api/web/coins/adstatus")
async def coins_adstatus(d: dict = Body(...)):
    """💰 কয়েন-সেকশনের 'বিজ্ঞাপন দেখে কয়েন' রো-র স্টেট"""
    try:
        _init = str(d.get("initData") or "")
        wuid, _ = tg_user_from_init(_init)
        if not wuid or not validate_tg_data(_init): return {"ok": False}
        st = await _adcoin_state(wuid)
        return {"ok": True, **st}
    except Exception as e:
        print(f"adcoin status error: {e}"); return {"ok": False}

@app.post("/api/web/coins/adcollect")
async def coins_adcollect(d: dict = Body(...)):
    """💰 বিজ্ঞাপন দেখে কয়েন কালেক্ট: +reward প্রতিবার, দিনে daily বার — শেষ হলে
    cooldown_h ঘণ্টা অপেক্ষা ('১২ ঘণ্টা পর আবার বিজ্ঞাপন দেখে আনলক করতে পারবেন')।
    মনিটেক rewarded হলে SDK-প্রমিস-ই প্রমাণ; ডাইরেক্ট লিঙ্ক হলে verified গেট (১০ সে) লাগবে।"""
    try:
        _init = str(d.get("initData") or "")
        wuid, _ = tg_user_from_init(_init)
        if not wuid or not validate_tg_data(_init): return {"ok": False, "msg": "auth"}
        if str(d.get("kind") or "monetag") == "direct":
            try: gid = ObjectId(str(d.get("gate_id") or ""))
            except Exception: return {"ok": False, "msg": "gate"}
            g = await db.ad_gates.find_one({"_id": gid, "uid": wuid, "flow": "adcoin", "status": "verified"})
            if not g: return {"ok": False, "msg": "gate"}
        st = await _adcoin_state(wuid)
        if not st["can"]: return {"ok": False, "msg": "cooldown", "cooldown_h": st["cooldown_h"], "n": st["n"], "daily": st["daily"]}
        now = datetime.datetime.utcnow()
        today = now.strftime("%Y-%m-%d")
        if st["n"] == 0:  # নতুন দিন বা কুলডাউন শেষ → ফ্রেশ কাউন্ট
            await db.users.update_one({"user_id": wuid}, {"$set": {"adcoins": {"day": today, "n": 1, "last": now}},
                                                          "$inc": {"coins": st["reward"]}})
        else:
            res = await db.users.update_one({"user_id": wuid, "adcoins.n": {"$lt": st["daily"]}},
                                            {"$inc": {"coins": st["reward"], "adcoins.n": 1},
                                             "$set": {"adcoins.last": now, "adcoins.day": today}})
            if res.modified_count != 1: return {"ok": False, "msg": "cooldown", "cooldown_h": st["cooldown_h"]}
        u2 = await db.users.find_one({"user_id": wuid})
        st3 = await _adcoin_state(wuid)
        # 🛠 ম্যানেজমেন্ট-রেকর্ড: অ্যাড দেখে কত কয়েন পেলো — সেটাও ইভেন্টে সেভ
        await stat_event("adcoin", wuid, coins=st["reward"])
        return {"ok": True, "coins": u2.get("coins", 0), "reward": st["reward"],
                "n": st3["n"], "daily": st["daily"], "can": st3["can"], "cooldown_h": st3["cooldown_h"],
                "cd_until_ms": (st3.get("cd_until_ms") or 0)}
    except Exception as e:
        print(f"adcoin collect error: {e}"); return {"ok": False, "msg": "error"}

class MonetagModel(BaseModel):
    action: str  # 'toggle' | 'add_code' | 'add_link' | 'del'
    value: str = ""
    enabled: bool | None = None

@app.get("/api/admin/monetag")
async def admin_monetag_get(auth: bool = Depends(verify_admin)):
    """📺 অ্যাডমিন: মনিটেক কনফিগ (সুইচ + সব এন্ট্রি)"""
    cfg = await monetag_get_cfg()
    return {"ok": True, **cfg}

@app.post("/api/admin/monetag")
async def admin_monetag(d: MonetagModel, auth: bool = Depends(verify_admin)):
    """📺 অ্যাডমিন মনিটেক-ম্যানেজার: সুইচ টগল + যত খুশি কোড/ডাইরেক্ট-লিঙ্ক যোগ + মুছে ফেলা"""
    try:
        if d.action == "toggle" and d.enabled is not None:
            await db.settings.update_one({"id": "monetag_ads"}, {"$set": {"enabled": bool(d.enabled)}}, upsert=True)
        elif d.action == "add_code":
            v = (d.value or "").strip()
            if not re.search(r"\d{6,}", v) and "<script" not in v.lower(): return {"ok": False, "msg": "bad_code"}
            await db.settings.update_one({"id": "monetag_ads"}, {"$addToSet": {"entries": {"type": "code", "value": v, "added_at": datetime.datetime.utcnow()}}}, upsert=True)
        elif d.action == "add_link":
            v = (d.value or "").strip()
            if not v.startswith(("http://", "https://")): return {"ok": False, "msg": "bad_url"}
            await db.settings.update_one({"id": "monetag_ads"}, {"$addToSet": {"entries": {"type": "link", "value": v, "added_at": datetime.datetime.utcnow()}}}, upsert=True)
        elif d.action == "del":
            await db.settings.update_one({"id": "monetag_ads"}, {"$pull": {"entries": {"value": d.value}}}, upsert=True)
        else: return {"ok": False, "msg": "bad_action"}
        cfg = await monetag_get_cfg()
        return {"ok": True, **cfg}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

@app.get("/api/admin/livestats")
async def admin_livestats(auth: bool = Depends(verify_admin)):
    """📊 লাইভ-স্ট্যাট (মালিকের ১১শ রাউন্ড): ডেইলি (আজ) + সাপ্তাহিক (আজসহ ৭ দিন) বক্স —
    অ্যাক্টিভ ইউজার / ডাউনলোড / অ্যাড-ভিউ / বিজ্ঞাপন-কয়েন / কয়েন-আনলক / VIP / শেয়ার-আনলক / রিকোয়েস্ট।
    ডেইলি প্রতি দিন ফ্রেশ, সাপ্তাহিক ৭ দিন পর অটো-ফ্রেশ (stat_events ৭ দিনে অটো-ক্লিন)।"""
    try:
        await cleanup_old_gates()
        now = datetime.datetime.utcnow()
        today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        d7 = today_start - datetime.timedelta(days=6)
        out = {}
        for tag, since in (("daily", today_start), ("weekly", d7)):
            active = await db.users.count_documents({"last_active": {"$gte": since}})
            downloads = await db.user_unlocks.count_documents({"unlocked_at": {"$gte": since}})
            ad_views = await db.ad_gates.count_documents({"started_at": {"$gte": since}})
            ev = {}
            for kind in ("adcoin", "coin_unlock_file", "coin_unlock_all", "unlock_ad", "file_unlock_ad", "share_unlock"):
                ev[kind] = await db.stat_events.count_documents({"kind": kind, "at": {"$gte": since}})
            try: reqs = await db.movie_requests.count_documents({"created_at": {"$gte": since}})
            except Exception: reqs = 0
            try: vip = await db.payments.count_documents({"created_at": {"$gte": since}, "status": "approved"})
            except Exception: vip = 0
            out[tag] = {"active": active, "downloads": downloads, "ad_views": ad_views, "requests": reqs, "vip": vip, **ev}
        return {"ok": True, **out}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

@app.get("/api/admin/activity")
async def admin_activity(w: int = 7, auth: bool = Depends(verify_admin)):
    """🛠 ম্যানেজমেন্ট-ট্যাবের ইউজার-অ্যাক্টিভিটি রেকর্ড (মালিকের নতুন নির্দেশ):
    ?w=1 → শেষ ২৪ ঘণ্টা (প্রতি দিন ফ্রেশ), ?w=7 → শেষ ৭ দিন (৭ দিন পর stat_events অটো-ক্লিন)।
    গ্রুপ: refer (কে কাকে ইনভাইট + পয়েন্ট), coin (কোন মুভির কোয়ালিটিতে কয়েন-খরচ),
    vip (VIP-কেনা), adcoin (অ্যাড দেখে কয়েন), bonus (ডেইলি-চেক-ইন), adunlock (অ্যাড দেখে আনলক)।
    প্রতিটা রেকর্ডে ইউজারের ফুল-নেম + @username (ইভেন্টের সময়ের স্ন্যাপশট) থাকে।"""
    try:
        now = datetime.datetime.utcnow()
        since = now - (datetime.timedelta(hours=24) if w == 1 else datetime.timedelta(days=7))
        _map = {
            "refer": ["refer_join"],
            "coin": ["coin_unlock_all", "coin_unlock_file"],
            "vip": ["vip_buy"],
            "adcoin": ["adcoin"],
            "bonus": ["daily_bonus"],
            "adunlock": ["unlock_ad", "file_unlock_ad"],
        }
        groups = {}
        for gk, kinds in _map.items():
            rows = await db.stat_events.find({"kind": {"$in": kinds}, "at": {"$gte": since}}).sort("at", -1).limit(120).to_list(120)
            groups[gk] = [{"uid": r.get("uid"), "name": r.get("name") or "User", "username": r.get("username") or "",
                           "detail": r.get("detail") or "", "coins": r.get("coins") or 0,
                           "at": (r.get("at").isoformat() if r.get("at") else "")} for r in rows]
        return {"ok": True, "w": w, "groups": groups}
    except Exception as e:
        return {"ok": False, "msg": str(e), "groups": {}}

# ==========================================
# 📖 মালিকের ১০ম রাউন্ড — AI গল্প-রিভিউ ("গল্পটা কেমন?"):
# বাংলা/English দুই ভাষাতেই; রেজাল্ট মুভি-ডকে ক্যাশ (ai_story.bn / ai_story.en — একবারই জেনারেট)
# AI কী সেট থাকলে রিয়েল LLM (OpenAI-কম্প্যাটিবল API — AI_API_KEY / AI_BASE_URL / AI_MODEL env),
# কী না থাকলে টাইটেল/ক্যাটাগরি থেকে সাজানো সংক্ষিপ্ত পরিচিতি (ফলব্যাক) — বট কখনো ক্র্যাশ করবে না
# ==========================================
TMDB_API_KEY = os.getenv("TMDB_API_KEY", "7dc544d9253bccc3cfecc1c677f69819")  # 💡 মিনি-অ্যাপের TMDB-কারোসেলের কী-ই সার্ভারেও (themoviedb.org ফ্রি)

def _tmdb_get(url: str):
    """সিঙ্ক TMDB GET (টাইমআউট ৮ সে) — asyncio.to_thread-এ চালানোর জন্য"""
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read().decode("utf-8"))

def _tmdb_clean_title(title) -> str:
    """🧼 জঞ্জাল-টাইটেল → শুধু আসল নাম: "The Colony (2013) Hindi Dubbed Full Movie HD"
    → "The Colony"। সাল/ভাষা/কোয়ালিটি-ট্যাগ/প্যারেন-থেক্সট সব ছুঁড়ে ফেলা হয়।"""
    t = str(title or "")
    t = re.sub(r"[(\[][^)\]]*[)\]]", " ", t)                                   # (2013)/(HDTC)/(480p)…
    t = re.sub(r"\b(19|20)\d{2}\b", " ", t)                                    # খোলা সাল
    t = re.sub(r"\b(hindi|bangla|bengali|tamil|telugu|malayalam|kannada|punjabi|marathi|english|korean|japanese|chinese|mandarin|spanish|french|german|turkish|urdu|arabic|dual\s*audio)\b", " ", t, flags=re.I)
    t = re.sub(r"\b(dubbed|dub|subbed|voice\s*over)\b", " ", t, flags=re.I)
    t = re.sub(r"\b(full\s*movie|movie|film|short\s*film|web\s*series|seasons?|episodes?|eps?)\b", " ", t, flags=re.I)
    t = re.sub(r"\b(hd|hdcam|hdts|hdrip|hq|cam|camrip|ts|tc|telesync|webscr|web\s?rip|webrip|web-?dl|webdl|dvds?cr|dvdrip|pre\s?dvds?|1080p|720p|480p|360p|2160p|4k|x264|x265|h\.?264|h\.?265|hevc|bluray|blu-?ray|brrip|bdrip|hdtv|org|print|msub|esub|bbsub|tsub|unofficial|complete|combined|encoded|aac|mp3|mkv|mp4|avi|zca)\b", " ", t, flags=re.I)
    t = re.sub(r"\b(s\d{1,2}\s*[-–]?\s*e\d{1,3}|s\d{1,2}\b|e\d{1,3}|ep\s*\d+|season\s*\d+|part\s*\d+|part\s*(one|two|three)|vol\.?\s*\d+|chapter\s*\d+|#\d+)\b", " ", t, flags=re.I)
    t = re.sub(r"[–—_|:#@*~^]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip(" -–—:|,.!?\"'")
    return t

def _tmdb_translate_bn(text: str) -> str:
    """🌐 মালিকের ১৪শ রাউন্ড (স্ক্রিনশট-৭): English-ওভারভিউ → বাংলা — Google-ট্রান্সলেট
    (gtx ফ্রি-এন্ডপয়েন্ট, কোনো API-কী লাগে না — প্রোডাকশন-সার্ভারেও চলবে)।
    🆕 ১৬শ রাউন্ড (স্ক্রিনশট-২, মালিকের নির্দেশ: "বাংলা ডিফল্ট থাকবে"): গুগল ফেল হলে
    **MyMemory ফ্রি প্রদানকারীর ফলব্যাক** — দুই-স্তরে চেষ্টা, না-হলে খালি রিটার্ন।"""
    t = (text or "").strip()
    if not t: return ""
    import urllib.parse as _up, urllib.request as _ur, json as _json
    # স্তর-১: Google gtx
    try:
        u = ("https://translate.googleapis.com/translate_a/single?client=gtx&sl=en&tl=bn&dt=t&q="
             + _up.quote(t[:1800]))
        req = _ur.Request(u, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        with _ur.urlopen(req, timeout=10) as r:
            d = _json.loads(r.read().decode())
        out = "".join(seg[0] for seg in (d[0] or []) if seg and seg[0]).strip()
        if out: return out
    except Exception as e:
        print(f"tmdb translate error: {e}")
    # 🆕 স্তর-২ (১৬শ): MyMemory ফলব্যাক — ফ্রি, বিনা কী
    try:
        u = ("https://api.mymemory.translated.net/get?q=" + _up.quote(t[:500]) + "&langpair=en|bn")
        req = _ur.Request(u, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
        with _ur.urlopen(req, timeout=10) as r:
            d = _json.loads(r.read().decode())
        out = str(((d or {}).get("responseData") or {}).get("translatedText") or "").strip()
        if out and "MYMEMORY WARNING" not in out.upper(): return out
    except Exception as e:
        print(f"tmdb translate fallback error: {e}")
    return ""

def _tmdb_pick_best(results, want: str, year: int, kind: str):
    """ফলগুলোর ভেতর থেকে সবচেয়ে মিলে যাওয়াটা: নাম-মিল + সাল-মিল স্কোর; নাহলে প্রথমটা (সবচেয়ে জনপ্রিয়)"""
    def _yr(r):
        return int(str(r.get("release_date" if kind == "movie" else "first_air_date") or "")[:4] or 0)
    def _score(r):
        s = 0
        name = str(r.get("title" if kind == "movie" else "name") or "").lower()
        w = want.lower()
        if name == w: s += 5
        elif name.startswith(w) or w.startswith(name): s += 3
        elif w in name or name in w: s += 2
        if year and _yr(r):
            if _yr(r) == year: s += 4
            elif abs(_yr(r) - year) == 1: s += 1
        return s
    try:
        return max(results, key=_score)
    except Exception:
        return results[0] if results else None

async def _tmdb_fetch_overview(title: str, year) -> dict:
    """🎬 মালিকের ১২শ+১৩শ রাউন্ড: AI বাদ — মুভির নাম+সাল দেখে TMDB থেকে অফিসিয়াল গল্প/সামারি
    (🇧🇩 bn-BD + 🇬🇧 en-US)। ১৩শ রাউন্ড-ফিক্স: জঞ্জাল-টাইটেল ("The Colony (2013) Hindi Dubbed
    Full Movie HD") ক্লিন হয় → **মাল্টি-স্ট্র্যাটেজি সার্চ**: ক্লিন-টাইটেল → শব্দ-ছাঁটা সংস্করণ →
    movie + tv দুটোই; TMDB-র year-ফিল্টার অনেক রিলিজে ফল খেয়ে ফেলে বলে সাল ছাড়াই খোঁজা হয়,
    তারপর সাল+নাম-মিল দেখে সেরা ফলটা নেওয়া হয়। রিটার্ন {"bn": "...", "en": "..."} / খালি ডিক্ট।"""
    try:
        clean = _tmdb_clean_title(title)
        if not clean: return {}
        y = 0
        try: y = int(re.sub(r"\D", "", str(year or ""))[:4] or 0)
        except Exception: y = 0
        words = clean.split()
        cands = [clean]
        if len(words) >= 3:
            cands.append(" ".join(words[:max(2, (len(words) * 6 + 9) // 10)]))  # ~৬০% শব্দ
        if len(words) >= 2:
            cands.append(" ".join(words[:2]))
        if len(words) >= 2:
            cands.append(words[0])  # শেষ-রিসোর্ট: শুধু প্রথম শব্দ ("Paro HDTC" → "Paro")
        seen = set()
        for q in cands:
            k = q.lower()
            if k in seen: continue
            seen.add(k)
            for kind in ("movie", "tv"):
                url = (f"https://api.themoviedb.org/3/search/{kind}?api_key={TMDB_API_KEY}"
                       f"&query={urllib.parse.quote(q)}&include_adult=true")
                try:
                    data = await asyncio.to_thread(_tmdb_get, url)
                except Exception:
                    continue
                results = (data or {}).get("results") or []
                if not results: continue
                pick = _tmdb_pick_best(results, clean, y, kind)
                if not pick: continue
                mid = pick.get("id")
                if not mid: continue
                out = {}
                for lang, lc in (("en", "en-US"), ("bn", "bn-BD")):
                    try:
                        det = await asyncio.to_thread(_tmdb_get, f"https://api.themoviedb.org/3/{kind}/{mid}?api_key={TMDB_API_KEY}&language={lc}")
                        ov = str((det or {}).get("overview") or "").strip()
                        if ov: out[lang] = ov
                    except Exception:
                        pass
                if out.get("en") or out.get("bn"):
                    # 🆕 ১৪শ রাউন্ড (স্ক্রিনশট-৭): বাংলা-ওভারভিউ TMDB-তে না থাকলে English-টা বাংলায়
                    # অনুবাদ করে দেওয়া হয় — "গল্পটা কেমন?" ডিফল্ট বাংলা দেখাবে, চাইলে English-টগল
                    if out.get("en") and not out.get("bn"):
                        _tb = _tmdb_translate_bn(out["en"])
                        if _tb: out["bn"] = _tb
                    return out
        return {}
    except Exception as e:
        print(f"tmdb overview error: {e}")
        return {}

@app.post("/api/web/movie/story")
async def movie_story(d: dict = Body(...)):
    """📖 'গল্পটা কেমন?' — 🆕 মালিকের ১২শ রাউন্ড: AI-রিভিউ **সম্পূর্ণ বাদ**। মুভির নাম+সাল দেখে
    TMDB-র অফিসিয়াল সামারি (overview) দেখানো হয় — 🇧🇩 বাংলা + 🇬🇧 English দুটোই একসাথে।
    ডকে ক্যাশ (tmdb_overview — একই টাইটেলের সব ডকে), তাই প্রতি ভিজিটে নেটওয়ার্ক-খরচ নেই।"""
    try:
        mid = str(d.get("movie_id") or "")
        if not mid or not ObjectId.is_valid(mid): return {"ok": False, "msg": "id"}
        m = await db.movies.find_one({"_id": ObjectId(mid)}, {"title": 1, "year": 1, "tmdb_overview": 1})
        if not m: return {"ok": False, "msg": "nomovie"}
        ov = m.get("tmdb_overview") or {}
        # 🆕 ১৬শ রাউন্ড (স্ক্রিনশট-২): ক্যাশে en আছে কিন্তু bn নেই → ইংরেজিটা বাংলায় অনুবাদ করে
        # ক্যাশে-ই বসিয়ে দিই — "গল্পটা কেমন?" ডিফল্ট **বাংলাই** দেখাবে (মালিকের নির্দেশ)
        if ov.get("en") and not ov.get("bn"):
            _tb = _tmdb_translate_bn(str(ov.get("en")))
            if _tb:
                ov["bn"] = _tb
                try: await db.movies.update_many({"title": m.get("title")}, {"$set": {"tmdb_overview": ov}})
                except Exception: pass
        if not (ov.get("en") or ov.get("bn")):
            ov = await _tmdb_fetch_overview(m.get("title") or "", m.get("year") or "")
            if ov.get("en") or ov.get("bn"):
                try: await db.movies.update_many({"title": m.get("title")}, {"$set": {"tmdb_overview": ov}})
                except Exception: pass
        bn = str(ov.get("bn") or "").strip()
        en = str(ov.get("en") or "").strip()
        if not bn and not en:
            return {"ok": True, "bn": "", "en": "", "empty": True}
        return {"ok": True, "bn": bn, "en": en, "empty": False}
    except Exception as e:
        print(f"movie story error: {e}")
        return {"ok": False}

@app.post("/api/web/view")
async def web_view(d: MovieActionModel):
    wuid, _ = tg_user_from_init(d.initData)
    if not wuid or not validate_tg_data(d.initData): return {"ok": False, "counted": False}
    try:
        movie = await db.movies.find_one({"_id": ObjectId(d.movie_id)}, {"title": 1, "photo_id": 1})
        if not movie: return {"ok": False, "counted": False}
        now = datetime.datetime.utcnow()
        day = now.strftime("%Y-%m-%d")
        counted = False
        try:
            res = await db.movie_views.update_one(
                {"uid": wuid, "movie_id": d.movie_id, "day": day},
                {"$setOnInsert": {"uid": wuid, "movie_id": d.movie_id, "day": day, "created_at": now}},
                upsert=True)
            counted = res.upserted_id is not None  # নতুন ইনসার্ট হলেই কেবল ১ ভিউ বসবে
        except Exception:
            counted = False  # আজকের ভিউ আগেই নেওয়া হয়েছে (ডুপ্লিকেট/রেস) → কাউন্ট হবে না
        if counted:
            try: await db.movies.update_one({"_id": ObjectId(d.movie_id)}, {"$inc": {"views": 1}})
            except Exception: pass
        # 🕒 দেখার হিস্ট্রি (নতুন ফিচার): পোস্ট খুললেই ইউজারের হিস্ট্রিতে উঠবে — মিনি-অ্যাপের History ট্যাব/হোম-স্ট্রিপ এটা থেকেই আসে
        try:
            await db.view_history.update_one(
                {"uid": wuid, "title": movie["title"]},
                {"$set": {"movie_id": d.movie_id, "photo_id": movie.get("photo_id"), "updated_at": now},
                 "$setOnInsert": {"created_at": now}},
                upsert=True)
        except Exception: pass
        # এই পোস্টের (একই টাইটেলের সব পার্ট মিলিয়ে) সর্বশেষ ভিউ কাউন্ট রিটার্ন
        agg = await db.movies.aggregate([{"$match": {"title": movie["title"]}}, {"$group": {"_id": None, "views": {"$sum": "$views"}}}]).to_list(1)
        return {"ok": True, "counted": counted, "views": (agg[0]["views"] if agg else 0)}
    except Exception as e:
        print(f"web view error: {e}")
        return {"ok": False, "counted": False}

@app.post("/api/web/like/toggle")
async def web_like_toggle(d: MovieActionModel):
    wuid, _ = tg_user_from_init(d.initData)
    if not wuid or not validate_tg_data(d.initData): return {"ok": False}
    title = await movie_title_by_id(d.movie_id)
    if not title: return {"ok": False}
    doc = await db.movie_likes.find_one({"key": title})
    liked = bool(doc and wuid in doc.get("users", []))
    if liked:
        await db.movie_likes.update_one({"key": title}, {"$pull": {"users": wuid}}, upsert=True)
        liked = False
    else:
        await db.movie_likes.update_one({"key": title}, {"$addToSet": {"users": wuid}}, upsert=True)
        liked = True
    doc = await db.movie_likes.find_one({"key": title})
    return {"ok": True, "liked": liked, "likes": len(doc.get("users", [])) if doc else 0}

@app.post("/api/web/share")
async def web_share(d: MovieActionModel):
    wuid, _ = tg_user_from_init(d.initData)
    if not wuid or not validate_tg_data(d.initData): return {"ok": False}
    title = await movie_title_by_id(d.movie_id)
    if not title: return {"ok": False}
    await db.movie_shares.update_one({"key": title}, {"$inc": {"count": 1}}, upsert=True)
    doc = await db.movie_shares.find_one({"key": title})
    return {"ok": True, "shares": doc.get("count", 0) if doc else 0}

# 🗳️ রেটিং পোল APIs — Must Watch / Good / Average (Worst অপশনটি পুরোপুরি বাদ — মালিকের নির্দেশে)
# নিয়ম: এক ইউজার এক ভোট — ভোট বদলাতে পারবে (আগেরটা সরে নতুনটা বসে), কিন্তু উঠাতে পারবে না
# (কোনো unvote/ডিলিট API-ই নেই)। সব কী মুভির টাইটেল দিয়ে — একই মুভির সব পার্ট একই পোল শেয়ার করে।
VOTE_OPTIONS = {"must": "Must Watch", "good": "Good", "avg": "Average"}

def _poll_percent(counts):
    """দর্শক-পরামর্শ পার্সেন্ট = (Must Watch + Good) ÷ মোট ভোট × ১০০"""
    total = sum(counts.values())
    if not total: return 0
    return int(round((counts.get("must", 0) + counts.get("good", 0)) * 100 / total))

async def poll_snapshot(title: str, uid: int = 0):
    """পোলের হিসাব — কাউন্ট সবসময় votes কালেকশন থেকে লাইভ অ্যাগ্রিগেট (ভোট বদলালেও সবসময় সঠিক থাকে)"""
    counts = {k: 0 for k in VOTE_OPTIONS}
    async for row in db.votes.aggregate([{"$match": {"title": title}}, {"$group": {"_id": "$option", "n": {"$sum": 1}}}]):
        if row["_id"] in counts: counts[row["_id"]] = row["n"]
    my = None
    if uid:
        doc = await db.votes.find_one({"title": title, "uid": uid}, {"option": 1})
        my = doc.get("option") if doc else None
    return {"counts": counts, "total": sum(counts.values()), "percent": _poll_percent(counts), "user_vote": my}

class VoteModel(BaseModel):
    movie_id: str; option: str; initData: str

@app.post("/api/web/poll/vote")
async def web_poll_vote(d: VoteModel):
    """🗳 ভোট দেওয়া/বদলানো — ভুয়া uid স্প্যাম আটকাতে initData ভেরিফাই করা হয়।
    ইউজার আগে ভোট দিয়ে থাকলে $set দিয়ে নতুন অপশনে বদলে যাবে — উঠানোর (মুছে ফেলার) কোনো পথ নেই।"""
    wuid, wname = tg_user_from_init(d.initData)
    if not wuid or not validate_tg_data(d.initData): return {"ok": False}
    if d.option not in VOTE_OPTIONS: return {"ok": False}
    title = await movie_title_by_id(d.movie_id)
    if not title: return {"ok": False}
    now = datetime.datetime.utcnow()
    await db.votes.update_one(
        {"title": title, "uid": wuid},
        {"$set": {"option": d.option, "name": wname, "updated_at": now}, "$setOnInsert": {"created_at": now}},
        upsert=True)
    snap = await poll_snapshot(title, wuid)
    return {"ok": True, **snap}

@app.get("/api/web/poll/{movie_id}")
async def web_poll(movie_id: str, uid: int = 0):
    title = await movie_title_by_id(movie_id)
    if not title: return {"ok": True, "counts": {}, "total": 0, "percent": 0, "user_vote": None}
    return {"ok": True, **(await poll_snapshot(title, uid))}

@app.post("/api/web/saved/toggle")
async def web_saved_toggle(d: MovieActionModel):
    wuid, _ = tg_user_from_init(d.initData)
    if not wuid or not validate_tg_data(d.initData): return {"ok": False}
    title = await movie_title_by_id(d.movie_id)
    if not title: return {"ok": False}
    user = await db.users.find_one({"user_id": wuid})
    saved = user.get("saved", []) if user else []
    if title in saved:
        await db.users.update_one({"user_id": wuid}, {"$pull": {"saved": title}})
        return {"ok": True, "saved": False}
    await db.users.update_one({"user_id": wuid}, {"$addToSet": {"saved": title}}, upsert=True)
    return {"ok": True, "saved": True}

@app.get("/api/web/saved/{uid}")
async def web_get_saved(uid: int):
    user = await db.users.find_one({"user_id": uid})
    if not user: return []
    saved_titles = user.get("saved", [])
    if not saved_titles: return []
    pipeline = [{"$match": {"title": {"$in": saved_titles}}}, {"$sort": {"created_at": -1}}, {"$group": {"_id": "$title", "photo_id": {"$first": "$photo_id"}, "clicks": {"$sum": "$clicks"}, "views": {"$sum": "$views"}, "year": {"$first": "$year"}, "categories": {"$first": "$categories"}, "files": {"$push": {"id": {"$toString": "$_id"}, "quality": {"$ifNull": ["$quality", "Main"]}}}}}]
    movies = await db.movies.aggregate(pipeline).to_list(len(saved_titles))
    for m in movies:
        m["title"] = m["_id"]  # 🚠 ফিক্স: সেভ-লেটের কার্ডেও "undefined" এমন সমস্যা থাকলে না যেনে
        m["is_adult"] = is_adult_movie(m)
    return movies

# ==========================================
# 🆕 নতুন ফিচার-সেটের API: আজকের আপলোড + লাইভ সার্চ সাজেশন + দেখার হিস্ট্রি +
#    আপকামিং/অ্যালার্ট + মুভি রিকোয়েস্ট (মিনি-অ্যাপ v2)
# ==========================================

@app.get("/api/movies/today")
async def get_today_movies():
    # 🆕 আজ (UTC দিনের শুরু থেকে) আপলোড হওয়া মুভি — টাইটেল-গ্রুপ করা, 🔞 অ্যাডাল্ট বাদ
    try:
        # 🆕 আজকের আপলোড = বাংলাদেশ (UTC+6) ক্যালেন্ডার-ডে — ৭ তারিখে আপলোড হলে ৭ তারিখ শেষ না হওয়া পর্যন্ত
        # "আজকের আপলোড"-এই থাকবে, ৮ তারিখ (BD সময়) হলেই অটো সরে যাবে। আগের ২৪-ঘণ্টা-রোলিং লজিক বদলানো হয়েছে
        # (মালিকের নির্দেশ: "১৩ ঘণ্টা হলেও আজকের তারিখে আপলোড হলে থাকবে")
        bd_now = datetime.datetime.utcnow() + datetime.timedelta(hours=6)
        today_start = bd_now.replace(hour=0, minute=0, second=0, microsecond=0) - datetime.timedelta(hours=6)
        pipeline = [
            {"$match": {"created_at": {"$gte": today_start}, "$nor": ADULT_MATCH_OR}}, {"$sort": {"created_at": -1}},
            {"$group": {"_id": "$title", "photo_id": {"$first": "$photo_id"}, "clicks": {"$sum": "$clicks"}, "views": {"$sum": "$views"}, "created_at": {"$max": "$created_at"}, "year": {"$first": "$year"}, "categories": {"$first": "$categories"}, "files": {"$push": {"id": {"$toString": "$_id"}, "quality": {"$ifNull": ["$quality", "Main"]}}}}},
            {"$sort": {"created_at": -1}},
            {"$addFields": {"title": "$_id"}}
        ]
        # 🆕 মালিকের নির্দেশ: "আজকের আপলোড"-এর পাশে আজ কয়টা আপলোড হলো সেটার ছোট কাউন্ট-ব্যাজ
        #    (আপকামিং ক্যাটালগের কাউন্ট-চিপের মতো) — মোট টাইটেল-গ্রুপ সংখ্যা X-Total-Count হেডারে যায়,
        #    লিস্টের শুরু ৩০টা দেখানো হয় (আগের $limit 30-এর বদলে পুরোটা গুনে স্লাইস করা হয়)
        movies = await db.movies.aggregate(pipeline).to_list(None)
        total_today = len(movies)
        movies = movies[:30]
        for m in movies:
            m["is_adult"] = is_adult_movie(m)
            m["files"] = sort_series_files(m["files"])
        return JSONResponse(content=jsonable_encoder(movies), headers={"X-Total-Count": str(total_today)})
    except Exception:
        return []

@app.get("/api/search/suggest")
async def search_suggest(q: str = ""):
    # 🔎 লাইভ সার্চ সাজেশন (২-৩ অক্ষরেই): বটের গ্রুপ-সার্চের স্মার্ট ম্যাচিং পুনঃব্যবহার —
    # টাইটেল + পোস্টার + কোয়ালিটি + সালসহ সাজেশন ফেরত যায়
    try:
        q = (q or "").strip()
        if len(q) < 2: return {"results": []}
        rows = await search_movies_smart(q, limit=8, enforce_digits=False)
        return {"results": rows}
    except Exception:
        return {"results": []}

@app.get("/api/web/history/{uid}")
async def web_get_history(uid: int):
    # 🕒 ইউজারের দেখার হিস্ট্রি (সর্বশেষ ৩০টা, সর্বশেষে দেখাটা আগে) — টাইটেল-গ্রুপ করা মুভি ডক
    try:
        rows = await db.view_history.find({"uid": uid}).sort("updated_at", -1).limit(30).to_list(30)
        titles = [r.get("title") for r in rows if r.get("title")]
        if not titles: return []
        pipeline = [
            {"$match": {"title": {"$in": titles}}}, {"$sort": {"created_at": -1}},
            {"$group": {"_id": "$title", "photo_id": {"$first": "$photo_id"}, "clicks": {"$sum": "$clicks"}, "views": {"$sum": "$views"}, "created_at": {"$max": "$created_at"}, "year": {"$first": "$year"}, "categories": {"$first": "$categories"}, "files": {"$push": {"id": {"$toString": "$_id"}, "quality": {"$ifNull": ["$quality", "Main"]}}}}},
        ]
        movies = await db.movies.aggregate(pipeline).to_list(len(titles))
        order = {t: i for i, t in enumerate(titles)}
        movies.sort(key=lambda mm: order.get(mm["_id"], 999))
        # 🆕 ১৬শ রাউন্ড (স্ক্রিনশট-৬): ইউজারের আনলক-করা ফাইল-আইডি সেট — প্রতি হিস্ট্রি-পোস্টে
        # "unlocked" ফিল্ড (ব্যাজ: 🔒 UNLOCKED) — ইউজার যেগুলো আনলক করেছে তা তালিকাতেই চোখে পড়বে
        _unl_ids = set()
        try:
            async for _u in db.user_unlocks.find({"user_id": uid}, {"movie_id": 1}):
                _unl_ids.add(str(_u.get("movie_id") or ""))
        except Exception:
            _unl_ids = set()
        for m in movies:
            # 🛠 ফিক্স: টাইটেল-গ্রুপ করা রো-তে "title" কপি করা হতো না — কার্ডে "undefined" দেখাচ্ছিল
            m["title"] = m["_id"]
            m["is_adult"] = is_adult_movie(m)
            m["files"] = sort_series_files(m["files"])
            try:
                m["unlocked"] = bool(_unl_ids and any(str(f.get("id")) in _unl_ids for f in (m.get("files") or [])))
            except Exception:
                m["unlocked"] = False
        return movies
    except Exception:
        return []

@app.delete("/api/web/history/{uid}")
async def web_clear_history(uid: int):
    # 🧹 হিস্ট্রি ক্লিয়ার — ইউজার নিজের পুরো হিস্ট্রি মুছতে পারবে
    try:
        await db.view_history.delete_many({"uid": uid})
        return {"ok": True}
    except Exception:
        return {"ok": False}

@app.get("/api/upcoming")
async def get_upcoming():
    # 🌟 অ্যাডমিন-যোগ করা আসন্ন মুভি (বটের /addupcoming দিয়ে যোগ হয়) — মিনি-অ্যাপের ক্যাটালগ মোডালে দেখাবে
    try:
        rows = await db.upcoming.find({}).sort("_id", -1).limit(60).to_list(60)
        for r in rows: r["_id"] = str(r["_id"])
        return rows
    except Exception:
        return []

@app.get("/api/pinned")
async def get_pinned_movies():
    # 📌 অ্যাডমিন-পিন করা মুভি (সর্বোচ্চ ৫) — পিনের অর্ডারেই মিনি-অ্যাপের "পিন করা মুভি" স্লাইডারে বসে
    try:
        pins = await db.pinned_movies.find({}).sort("order", 1).to_list(5)
        titles = [p.get("title") for p in pins if p.get("title")]
        if not titles: return []
        pipeline = [
            {"$match": {"title": {"$in": titles}}}, {"$sort": {"created_at": -1}},
            {"$group": {"_id": "$title", "photo_id": {"$first": "$photo_id"}, "clicks": {"$sum": "$clicks"}, "views": {"$sum": "$views"}, "created_at": {"$max": "$created_at"}, "year": {"$first": "$year"}, "categories": {"$first": "$categories"}, "files": {"$push": {"id": {"$toString": "$_id"}, "quality": {"$ifNull": ["$quality", "Main"]}}}}},
        ]
        movies = await db.movies.aggregate(pipeline).to_list(len(titles))
        order = {t: i for i, t in enumerate(titles)}
        movies.sort(key=lambda mm: order.get(mm["_id"], 999))
        for m in movies:
            # 🛠 ফিক্স: গ্রুপ-পাইপলাইনে টাইটেল "_id"-তে থাকে, "title"-এ কপি করা হতো না —
            # ফলে পিন স্লাইডারের কার্ডে মুভির নামের বদলে "undefined" দেখাচ্ছিল (মালিকের রিপোর্ট)।
            m["title"] = m["_id"]
            m["is_adult"] = is_adult_movie(m)
            m["files"] = sort_series_files(m["files"])
        return movies
    except Exception:
        return []

@app.get("/api/admin/pinned")
async def admin_get_pinned(auth: bool = Depends(verify_admin)):
    # 📌 প্যানেলে কোন কোন টাইটেল পিন করা আছে দেখাতে
    rows = await db.pinned_movies.find({}).sort("order", 1).to_list(10)
    for r in rows: r["_id"] = str(r["_id"])
    return rows

@app.post("/api/admin/pin")
async def admin_pin_movie(d: dict = Body(...), auth: bool = Depends(verify_admin)):
    # 📌 প্যানেলের মুভি টেবিল থেকে পিন/আনপিন টগল — সর্বোচ্চ ৫টা পিন থাকতে পারে
    title = (d.get("title") or "").strip()
    if not title: return {"ok": False, "detail": "টাইটেল খালি"}
    try:
        exist = await db.pinned_movies.find_one({"title": title})
        if exist:
            await db.pinned_movies.delete_one({"_id": exist["_id"]})
            return {"ok": True, "pinned": False}
        count = await db.pinned_movies.count_documents({})
        if count >= 5: return {"ok": False, "detail": "সর্বোচ্চ ৫টা মুভি পিন করা যায় — আগে কোনোটা আনপিন করুন"}
        last = await db.pinned_movies.find_one({}, sort=[("order", -1)])
        order = (last.get("order", 0) + 1) if last else 1
        await db.pinned_movies.insert_one({"title": title, "order": order, "created_at": datetime.datetime.utcnow()})
        return {"ok": True, "pinned": True}
    except Exception as e:
        return {"ok": False, "detail": str(e)}

class AlertToggleModel(BaseModel):
    initData: str
    upc_id: str
    title: str = ""

@app.post("/api/alert/toggle")
async def alert_toggle(d: AlertToggleModel):
    # 🔔 আসন্ন মুভিতে অ্যালার্ট অন/অফ — মুভি আপলোড হলে অ্যালার্ট ইউজার অটোমেটিক নোটিফিকেশন পাবে
    wuid, _ = tg_user_from_init(d.initData)
    if not wuid or not validate_tg_data(d.initData): return {"ok": False}
    try:
        exist = await db.movie_alerts.find_one({"uid": wuid, "upc_id": d.upc_id})
        if exist:
            await db.movie_alerts.delete_one({"_id": exist["_id"]})
            return {"ok": True, "on": False}
        await db.movie_alerts.insert_one({"uid": wuid, "upc_id": d.upc_id, "title": d.title or "", "title_norm": _norm_title(d.title or ""), "created_at": datetime.datetime.utcnow()})
        return {"ok": True, "on": True}
    except Exception:
        return {"ok": False}

@app.get("/api/alerts/{uid}")
async def get_alerts(uid: int):
    # 🔔 এই ইউজার কোন কোন আপকামিং মুভিতে অ্যালার্ট দিয়েছে (মিনি-অ্যাপ বাটনের অবস্থা দেখাতে)
    try:
        rows = await db.movie_alerts.find({"uid": uid}).to_list(100)
        return [str(r.get("upc_id")) for r in rows if r.get("upc_id")]
    except Exception:
        return []

class MovieRequestModel(BaseModel):
    initData: str
    title: str
    year: str = ""  # 📅 অপশনাল রিলিজ-সাল (ইউজার দিলে মুভি খুঁজে পাওয়া সহজ)

@app.post("/api/request/create")
async def request_create(d: MovieRequestModel):
    # 📩 মুভি রিকোয়েস্ট: ইউজার চাওয়া মুভি সরাসরি অ্যাডমিন প্যানেলে জমা হয় + মালিকের বটে মেসেজ যায়
    # 🛠 ফিক্স: আগে tg_user_from_init-এর দ্বিতীয় রিটার্ন (first_name স্ট্রিং)-এ .get() ডাকা হচ্ছিল →
    # প্রতিবার AttributeError → 500 → মিনি-অ্যাপে "সার্ভার ব্যস্ত"। এখন user-অবজেক্ট নিজেই parse করা হয়।
    try:
        parsed = dict(urllib.parse.parse_qsl(d.initData or ""))
        uobj = json.loads(parsed.get("user", "{}"))
    except Exception:
        uobj = {}
    wuid = int(uobj.get("id") or 0)
    if not wuid or not validate_tg_data(d.initData): return {"ok": False, "tg": True}
    title = (d.title or "").strip()[:120]
    if len(title) < 2: return {"ok": False, "msg": "মুভির নাম লিখুন"}
    # 📅 সাল (অপশনাল): বাংলা সংখ্যা (২০২৬) হলে ইংরেজিতে (2026) কনভার্ট — খোঁজা সহজ হয়
    _bn2en = {"০": "0", "১": "1", "২": "2", "৩": "3", "৪": "4", "৫": "5", "৬": "6", "৭": "7", "৮": "8", "৯": "9"}
    yr = "".join(_bn2en.get(ch, ch) for ch in (d.year or "").strip())[:6]
    if yr and not any(c.isdigit() for c in yr): yr = ""
    fname = uobj.get("first_name") or "User"
    uname = ("@" + uobj["username"]) if uobj.get("username") else ""
    try:
        ins = await db.movie_requests.insert_one({"uid": wuid, "name": fname, "username": uname, "title": title, "year": yr, "status": "pending", "created_at": datetime.datetime.utcnow()})
    except Exception as e:
        print(f"request insert error: {e}")
        return {"ok": False}
    # (মালিকের নির্দেশ: রিকোয়েস্ট এখন আর বটে যায় না — সরাসরি অ্যাডমিন প্যানেলের "রিকোয়েস্ট" ট্যাবে জমা হয়)
    # 🧠 মালিকের নতুন নির্দেশ — অটো-ক্যাপচার: ইউজার রিকোয়েস্ট করার সময়ই আমাদের মুভি-DB-তে ওই মুভি
    # আগে থেকে থাকলে (ছোট/ভুল-লেখা নামেও স্মার্ট-ম্যাচ ধরবে) — রিকোয়েস্টের নাম **নিজে থেকে** ফুল-টাইটেল
    # বদলে যাবে + অ্যাডমিন প্যানেলে 'ডান' হয়ে যাবে + ইউজার সাথে সাথে মেনশন+পোস্টারসহ অ্যালার্ট পাবে।
    try:
        _m = await find_movie_match_for_request(title, yr)
        if _m and _m.get("_id"):
            _full = str(_m.get("title") or title)
            _upd = {"title": _full, "status": "done", "movie_id": str(_m["_id"])}
            if yr and yr in _full: _upd["year"] = ""  # সাল টাইটেলে এমনিতে থাকলে ডাবল হবে না
            await db.movie_requests.update_one({"_id": ins.inserted_id}, {"$set": _upd})
            await _send_request_alert(wuid, _m)
            print(f"🧠 রিকোয়েস্ট অটো-ক্যাপচার: '{title}' → ফুল-টাইটেল '{_full}' + ইউজার {wuid}-কে অ্যালার্ট গেছে")
    except Exception as _am:
        print(f"⚠️ request auto-capture error: {_am}")
    return {"ok": True}

@app.get("/api/requests")
async def public_requests_list():
    # 📋 পাবলিক রিকোয়েস্ট লিস্ট — 🛠 ডিডুপ (মালিকের রিকোয়েস্ট): একই মুভি কেউ বারবার চাইলেও লিস্টে
    # একটাই এন্ট্রি — নাম একবারই দেখাবে, সাথে "N বার" কাউন্ট; অন্য মুভি চাইলে সেটা আলাদা এন্ট্রি।
    # এন্ট্রির নাম/স্ট্যাটাস = সর্বশেষ রিকোয়েস্টেরটা (সর্বশেষ ৩০০টা স্ক্যান করে)।
    try:
        rows = await db.movie_requests.find({}).sort("created_at", -1).limit(300).to_list(300)
        seen = {}
        for r in rows:
            key = str(r.get("title") or "").strip().upper()
            if not key: continue
            if key not in seen:
                seen[key] = {"_id": str(r["_id"]), "title": r.get("title", ""), "name": r.get("name", "User"), "status": r.get("status", "pending"), "created_at": r.get("created_at"), "year": r.get("year", "") or "", "req_count": 1,
                             # 🖼️ নোটিফায়ার ম্যাচ করা আসল movie_id (আপলোড-অ্যালার্ট দেওয়ার সময় সেভ হয়) — সবচেয়ে নির্ভুল
                             "req_movie_id": str(r.get("movie_id") or "") if ObjectId.is_valid(str(r.get("movie_id") or "")) else ""}
            else:
                seen[key]["req_count"] += 1
                # গ্রুপে কোনো এন্ট্রিতে আসল movie_id থাকলে সেটাই ধরা হবে (শেষ এন্ট্রির স্ট্যাটাস done হলেও কাজ করে)
                if not seen[key].get("req_movie_id") and r.get("movie_id") and ObjectId.is_valid(str(r.get("movie_id"))):
                    seen[key]["req_movie_id"] = str(r["movie_id"])
        out = list(seen.values())
        # 🖼️ মালিকের ১১শ রাউন্ড (স্ক্রিনশট-৮): রিকোয়েস্টের সাথে ম্যাচড-মুভি আছে কি না দেখা —
        # ম্যাচ পেলে poster + movie_id পাঠানো হয়; পেন্ডিং হলেও ইউজার পোস্টারে ক্লিক করে
        # বটে ?start=m_<id> ফ্লো দিয়ে (নতুন হলে অটো-স্টার্ট) মুভি-পোস্টার + Watch Now পাবে।
        # 🛠 ফিক্স (মালিকের রিপোর্ট: "সারফিরার পোস্টার দেখাচ্ছে না"): আগে শুধু টাইটেল-ম্যাচ হত —
        # নোটিফায়ারের সেভ করা movie_id থাকলে সেটিই আগে ব্যবহার হবে, না পেলে টাইটেল-ম্যাচ ফলব্যাক।
        cand = await db.movies.find({}, {"title": 1, "photo_id": 1}).sort("created_at", -1).limit(200).to_list(200)
        # 🧠 টোকেন-ভিত্তিক স্মার্ট-ম্যাচ (মালিকের নতুন নির্দেশ) — ছোট/ভুল-লেখা রিকোয়েস্ট-নামেও
        # আপলোড করা মুভির সেম পোস্টার লিস্টে ধরা পড়বে
        _cand_norm = [(str(m["_id"]), str(m.get("title") or ""), str(m.get("photo_id") or "")) for m in cand]
        _req_mids = sorted({it.get("req_movie_id") for it in out if it.get("req_movie_id")})
        _req_photo_map = {}
        if _req_mids:
            try:
                async for _mm in db.movies.find({"_id": {"$in": [ObjectId(x) for x in _req_mids]}}, {"photo_id": 1}):
                    _req_photo_map[str(_mm["_id"])] = str(_mm.get("photo_id") or "")
            except Exception: pass
        for item in out:
            try:
                _rmid = item.pop("req_movie_id", "") or ""
                if _rmid:
                    item["movie_id"] = _rmid
                    item["photo_id"] = _req_photo_map.get(_rmid, "")
                    if item.get("photo_id"): continue  # আসল পোস্টার পাওয়া গেছে — টাইটেল-ম্যাচের দরকার নেই
                _it_t = str(item.get("title") or "")
                if not _it_t: continue
                for mid, mn, ph in _cand_norm:
                    if not mn: continue
                    if req_title_match(_it_t, str(item.get("year") or ""), mn):
                        item["movie_id"] = mid; item["photo_id"] = ph
                        break
            except Exception: pass
        return out
    except Exception as e:
        print(f"public requests error: {e}")
        return []

@app.get("/api/admin/requests")
async def admin_get_requests(auth: bool = Depends(verify_admin)):
    # 📋 প্যানেলের "রিকোয়েস্ট" ট্যাব — সর্বশেষ ২০০টা রিকোয়েস্ট
    rows = await db.movie_requests.find({}).sort("created_at", -1).limit(200).to_list(200)
    for r in rows: r["_id"] = str(r["_id"])
    return rows

class RequestUpdateModel(BaseModel):
    id: str
    title: str = None
    status: str = None

@app.post("/api/admin/request/update")
async def admin_request_update(d: RequestUpdateModel, auth: bool = Depends(verify_admin)):
    # ✏️ অ্যাডমিন রিকোয়েস্ট বদলাতে পারবে: টাইটেল এডিট + স্ট্যাটাস (pending ↔ done)
    upd = {}
    if d.title is not None and d.title.strip(): upd["title"] = d.title.strip()[:120]
    if d.status in ("pending", "done"): upd["status"] = d.status
    if not upd: return {"ok": False}
    try:
        old = await db.movie_requests.find_one({"_id": ObjectId(d.id)})
        await db.movie_requests.update_one({"_id": ObjectId(d.id)}, {"$set": upd})
        # 🧠 মালিকের নতুন নির্দেশ: অ্যাডমিন রিকোয়েস্টে **ডান** চাপলে —
        # ① মুভি-DB থেকে ম্যাচ খুঁজে রিকোয়েস্টের নাম নিজে থেকে ফুল-টাইটেল বদলে যাবে + পোস্টার জুড়বে
        # ② রিকোয়েস্টকারী ইউজার @username-মেনশন + পোস্টারসহ অ্যালার্ট পাবে (আপলোড-হুক মিস করলেও ধরা পড়বে)
        if upd.get("status") == "done" and old and old.get("status") != "done":
            try:
                _m = None
                _old_mid = str(old.get("movie_id") or "")
                if _old_mid and ObjectId.is_valid(_old_mid):
                    _m = await db.movies.find_one({"_id": ObjectId(_old_mid)}, {"title": 1, "photo_id": 1})
                if not _m:
                    _m = await find_movie_match_for_request(str(old.get("title") or ""), str(old.get("year") or ""))
                if _m and _m.get("_id"):
                    _full = str(_m.get("title") or old.get("title") or "")
                    _u2 = {"movie_id": str(_m["_id"])}
                    if _full: _u2["title"] = _full
                    _oy = str(old.get("year") or "")
                    if _oy and _oy in _full: _u2["year"] = ""
                    await db.movie_requests.update_one({"_id": old["_id"]}, {"$set": _u2})
                    if old.get("uid"): await _send_request_alert(int(old.get("uid")), _m)
                    print(f"🧠 অ্যাডমিন-ডান অটো-ক্যাপচার: '{old.get('title')}' → '{_full}' + ইউজার {old.get('uid')}-কে অ্যালার্ট")
            except Exception as _de:
                print(f"⚠️ admin-done auto-capture error: {_de}")
        return {"ok": True}
    except Exception:
        return {"ok": False}

@app.delete("/api/admin/request/{rid}")
async def admin_request_delete(rid: str, auth: bool = Depends(verify_admin)):
    try:
        await db.movie_requests.delete_one({"_id": ObjectId(rid)})
        return {"ok": True}
    except Exception:
        return {"ok": False}

@app.delete("/api/admin/requests")
async def admin_requests_delete_all(auth: bool = Depends(verify_admin)):
    # 🗑 মালিকের নতুন নির্দেশ: রিকোয়েস্ট-ট্যাবে "সব ডিলিট" বাটন — এক ক্লিকে সব মুভি-রিকোয়েস্ট মুছে যাবে
    # (একটা একটা করে মোছার ঝামেলা বাদ; একটা করে ডিলিটও আগের মতোই চলবে)
    try:
        res = await db.movie_requests.delete_many({})
        return {"ok": True, "count": res.deleted_count}
    except Exception:
        return {"ok": False}

# ==========================================
# 📢 অ্যাডমিন-প্যানেল ব্রডকাস্ট-ম্যানেজার (মালিকের নতুন নির্দেশ — আলাদা লেআউট):
#   GET    /api/admin/broadcasts      → সব ব্রডকাস্ট-রেকর্ড (নতুন-আগে, সর্বশেষ ১০০)
#   POST   /api/admin/broadcast/edit  → টেক্সট/ক্যাপশন এডিট — সব ইউজারের চ্যাটের মেসেজও এডিট হবে
#   DELETE /api/admin/broadcast/{id}  → এক ব্রডকাস্ট সব ইউজারের চ্যাট থেকে ডিলিট + রেকর্ড মুছবে
#   DELETE /api/admin/broadcasts      → এক ক্লিকে সব ব্রডকাস্ট — সব ইউজারের চ্যাট থেকে ডিলিট
# • যে ইউজারের কাছে ব্রডকাস্ট যায়নি (ব্লক/বন্ধ) তার কপি-রেকর্ড নেই → প্যানেলের লিস্টেও থাকবে না
# • bcast_del ঘণ্টা (ডিফল্ট ২৪) পর রেকর্ড broadcast_purge_worker দিয়ে লিস্ট থেকেও অটো-মুছে যায়
# ==========================================
async def _bcast_delete_msgs(doc: dict):
    """🗑 এক ব্রডকাস্টের সব ডেলিভার্ড-কপি ইউজারের চ্যাট থেকে মুছে দেয় + auto_delete-রেকর্ডও পরিষ্কার"""
    delivered = doc.get("delivered") or []
    done = 0
    for ref in delivered:
        try:
            await db.auto_delete.delete_many({"chat_id": ref.get("u"), "message_id": ref.get("m")})
        except Exception:
            pass
        try:
            await bot.delete_message(chat_id=ref.get("u"), message_id=ref.get("m"))
            done += 1
        except Exception:
            pass
    print(f"🗑 ব্রডকাস্ট-ডিলিট (btype={doc.get('btype')}): {done}/{len(delivered)} ইউজারের চ্যাট থেকে মুছে ফেলা হয়েছে।")

async def _bcast_edit_msgs(doc: dict, new_caption: str) -> int:
    """✏️ এক ব্রডকাস্টের টেক্সট/ক্যাপশন সব ইউজারের চ্যাটে এডিট করে (best-effort — ব্লকড ইউজার বাদ)"""
    delivered = doc.get("delivered") or []
    ctype = doc.get("content_type") or "text"
    ok = 0
    for ref in delivered:
        try:
            if ctype == "text":
                await bot.edit_message_text(chat_id=ref.get("u"), message_id=ref.get("m"), text=new_caption, parse_mode="HTML")
            else:
                await bot.edit_message_caption(chat_id=ref.get("u"), message_id=ref.get("m"), caption=new_caption, parse_mode="HTML")
            ok += 1
        except Exception:
            pass
    return ok

@app.get("/api/admin/broadcasts")
async def admin_get_broadcasts(auth: bool = Depends(verify_admin)):
    # 📢 প্যানেলের "ব্রডকাস্ট" ট্যাব — সর্বশেষ ১০০টা রেকর্ড; বিশাল delivered-অ্যারে পাঠাই না
    rows = await db.broadcasts.find({}).sort("created_at", -1).limit(100).to_list(100)
    out = []
    for r in rows:
        r["_id"] = str(r["_id"])
        r["delivered_count"] = len(r.get("delivered") or [])
        r.pop("delivered", None)
        out.append(r)
    return out

class BroadcastEditModel(BaseModel):
    id: str
    caption: str

@app.post("/api/admin/broadcast/edit")
async def admin_broadcast_edit(d: BroadcastEditModel, auth: bool = Depends(verify_admin)):
    # ✏️ ব্রডকাস্ট এডিট: রেকর্ডের ক্যাপশন বদল + সব ইউজারের চ্যাটের মেসেজও নতুন টেক্সটে এডিট (best-effort)
    new_cap = (d.caption or "").strip()
    if not new_cap:
        return {"ok": False, "msg": "খালি টেক্সট দেওয়া যাবে না"}
    new_cap = new_cap[:4000]
    try:
        doc = await db.broadcasts.find_one({"_id": ObjectId(d.id)})
        if not doc:
            return {"ok": False, "msg": "ব্রডকাস্ট-রেকর্ড পাওয়া যায়নি"}
        await db.broadcasts.update_one({"_id": doc["_id"]}, {"$set": {"caption": new_cap}})
        edited = await _bcast_edit_msgs(doc, new_cap)
        return {"ok": True, "edited": edited}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

@app.delete("/api/admin/broadcasts")
async def admin_broadcast_delete_all(auth: bool = Depends(verify_admin)):
    # 🗑 এক ক্লিকে সব ব্রডকাস্ট ডিলিট — মেসেজগুলো ব্যাকগ্রাউন্ডে সব ইউজারের চ্যাট থেকে মুছে যায়
    try:
        docs = await db.broadcasts.find({}).to_list(1000)
        if not docs:
            return {"ok": True, "count": 0, "messages": 0}
        await db.broadcasts.delete_many({})
        n_msgs = sum(len(d.get("delivered") or []) for d in docs)
        asyncio.create_task(_bcast_delete_all_task(docs))
        return {"ok": True, "count": len(docs), "messages": n_msgs}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

async def _bcast_delete_all_task(docs):
    for d in docs:
        await _bcast_delete_msgs(d)

@app.delete("/api/admin/broadcast/{bid}")
async def admin_broadcast_delete(bid: str, auth: bool = Depends(verify_admin)):
    # 🗑 এক ব্রডকাস্ট ডিলিট: রেকর্ড সাথে সাথে মুছে যাবে, ইউজারের চ্যাটের কপিগুলো ব্যাকগ্রাউন্ডে মুছবে
    try:
        doc = await db.broadcasts.find_one({"_id": ObjectId(bid)})
        if not doc:
            return {"ok": False, "msg": "ব্রডকাস্ট-রেকর্ড পাওয়া যায়নি"}
        await db.broadcasts.delete_one({"_id": doc["_id"]})
        asyncio.create_task(_bcast_delete_msgs(doc))
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

# ==========================================
# ⏰ অ্যাডমিন-প্যানেল শিডিউল API (মালিকের নতুন শিডিউল-সিস্টেমের কন্ট্রোল):
#   GET    /api/admin/schedule        → সব শিডিউল (নতুন-আগে) + বাকি সময়
#   POST   /api/admin/schedule/update → মিনিট বদল (৩০ → ১৫: প্রথম কিউ-আইটেমের কাউন্টডাউন নতুন করে শুরু)
#   POST   /api/admin/schedule/publish → এখনই ম্যানুয়ালি পাবলিশ
#   DELETE /api/admin/schedule/{id}   → শিডিউল বাতিল/মুছে ফেলা
# ==========================================
@app.get("/api/admin/schedule")
async def admin_schedule_list(auth: bool = Depends(verify_admin)):
    try:
        now = datetime.datetime.utcnow()
        out = []
        async for s in db.scheduled_posts.find({"status": {"$in": ["waiting", "published"]}}).sort("created_at", 1).limit(100):
            it = {"_id": str(s["_id"]), "title": s.get("title", ""), "quals": s.get("quals") or [],
                  "action": s.get("action", "bcast"), "minutes": s.get("minutes", 30),
                  "status": s.get("status"), "admin_name": s.get("admin_name", "Admin"),
                  "created_at": s.get("created_at"), "publish_at": s.get("publish_at"),
                  "published_at": s.get("published_at"), "remaining_sec": None}
            if s.get("status") == "waiting":
                pa = s.get("publish_at")
                if pa:
                    it["remaining_sec"] = max(0, int((pa - now).total_seconds()))
                else:
                    it["remaining_sec"] = -1  # কিউতে অপেক্ষমাণ — আগেরটা পাবলিশ হলে টাইমার শুরু হবে
            out.append(it)
        return {"ok": True, "items": out}
    except Exception as e:
        return {"ok": False, "msg": str(e), "items": []}

@app.post("/api/admin/schedule/update")
async def admin_schedule_update(d: dict = Body(...), auth: bool = Depends(verify_admin)):
    # ⏱️ টাইম বদল (মালিকের নির্দেশ: "৩০ মিনিটের জায়গায় উল্টে ১৫ মিনিট হয়ে যাবে") —
    # • বদলানো আইটেমটা যদি কিউর **প্রথম** হয় → কাউন্টডাউন এখনই থেকে নতুন মিনিটে শুরু হয়
    # • পরের আইটেম হলে → শুধু মিনিট বদলাবে (আগেরটা পাবলিশ হলে নতুন মিনিটেই কাউন্টডাউন শুরু হবে)
    #   (প্রথম আইটেমের চলমান কাউন্টডাউন অযথা রিসেট হবে না — সিরিয়াল কিউ অক্ষত)
    try:
        sid = str(d.get("id") or "")
        minutes = int(d.get("minutes") or 0)
        if not sid or not (1 <= minutes <= 1440):
            return {"ok": False, "msg": "bad_input"}
        doc = await db.scheduled_posts.find_one({"_id": ObjectId(sid), "status": "waiting"})
        if not doc: return {"ok": False, "msg": "not_found"}
        first = await db.scheduled_posts.find_one({"status": "waiting"}, sort=[("created_at", 1)])
        if first and first["_id"] == doc["_id"]:
            # প্রথম আইটেম — কাউন্টডাউন নতুন করে শুরু (এখন থেকে নতুন মিনিট)
            await db.scheduled_posts.update_one({"_id": doc["_id"]}, {"$set": {"minutes": minutes, "publish_at": datetime.datetime.utcnow() + datetime.timedelta(minutes=minutes)}})
        else:
            # কিউ-মধ্যস্থ আইটেম — মিনিট সেভ; আগেরটা পাবলিশ হলে এই নতুন মিনিটেই গোনা শুরু হবে
            await db.scheduled_posts.update_one({"_id": doc["_id"]}, {"$set": {"minutes": minutes, "publish_at": None}})
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

@app.post("/api/admin/schedule/publish")
async def admin_schedule_publish(d: dict = Body(...), auth: bool = Depends(verify_admin)):
    # ▶ এখনই ম্যানুয়ালি পাবলিশ (মালিকের নির্দেশ: "চাইলে এটা ম্যানুয়ালি করবো") —
    # পাবলিশ হলে পরের অপেক্ষমাণ আইটেমের কাউন্টডাউন নতুন করে শুরু হয় (_sched_publish_item নিজেই সামলায়)
    try:
        sid = str(d.get("id") or "")
        doc = await db.scheduled_posts.find_one({"_id": ObjectId(sid), "status": "waiting"})
        if not doc: return {"ok": False, "msg": "not_found"}
        ok, err = await _sched_publish_item(doc)
        return {"ok": True, "log_ok": ok, "log_err": err}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

@app.delete("/api/admin/schedule/{sid}")
async def admin_schedule_delete(sid: str, auth: bool = Depends(verify_admin)):
    # 🗑 শিডিউল বাতিল — বাতিল হলে পরের কিউ-আইটেমের টাইমার আগেই শুরু করে দেওয়া হয় (কিউ আটকে থাকবে না)
    try:
        doc = await db.scheduled_posts.find_one({"_id": ObjectId(sid), "status": "waiting"})
        if not doc:
            await db.scheduled_posts.delete_one({"_id": ObjectId(sid)})
            return {"ok": True}
        await db.scheduled_posts.delete_one({"_id": doc["_id"]})
        nxt = await db.scheduled_posts.find_one({"status": "waiting", "publish_at": None}, sort=[("created_at", 1)])
        if nxt and not await db.scheduled_posts.find_one({"status": "waiting", "publish_at": {"$ne": None}}):
            await db.scheduled_posts.update_one({"_id": nxt["_id"]}, {"$set": {"publish_at": datetime.datetime.utcnow() + datetime.timedelta(minutes=int(nxt.get("minutes") or 30))}})
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "msg": str(e)}

class RequestReplyModel(BaseModel):
    id: str
    text: str

@app.post("/api/admin/request/reply")
async def admin_request_reply(d: RequestReplyModel, auth: bool = Depends(verify_admin)):
    # 💬 প্যানেল থেকে রিকোয়েস্টারকে বটের মাধ্যমে সরাসরি উত্তর + রিকোয়েস্ট Done করা
    text = (d.text or "").strip()[:1000]
    if not text: return {"ok": False, "detail": "উত্তর খালি"}
    try:
        r = await db.movie_requests.find_one({"_id": ObjectId(d.id)})
        if not r: return {"ok": False, "detail": "রিকোয়েস্ট পাওয়া যায়নি"}
        # 🎬 মালিকের নির্দেশ: "অ্যাপ খুলুন" বাটনে ক্লিক করলে সরাসরি Render-এর লিংক না দেখিয়ে
        # Telegram-এর ভেতর থেকেই মিনি-অ্যাপ (WebApp) ওপেন হবে — সামনে অ্যাপের হোম পেজ (সব মুভিসহ) দেখাবে।
        if APP_URL:
            kb = types.InlineKeyboardMarkup(inline_keyboard=[[types.InlineKeyboardButton(text="🎬 অ্যাপ খুলুন", web_app=types.WebAppInfo(url=APP_URL))]])
        else:
            kb = types.InlineKeyboardMarkup(inline_keyboard=[[types.InlineKeyboardButton(text="🎬 অ্যাপ খুলুন", url=f"https://t.me/{BOT_USERNAME}")]])
        await bot.send_message(r["uid"], f"📬 <b>তোমার রিকোয়েস্টের আপডেট!</b>\n\n🎬 রিকোয়েস্ট: <b>{r.get('title', '')}</b>\n\n💬 <b>অ্যাডমিনের উত্তর:</b>\n{text}", parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
        await db.movie_requests.update_one({"_id": r["_id"]}, {"$set": {"status": "done", "replied": True, "replied_at": datetime.datetime.utcnow()}})
        return {"ok": True}
    except Exception as e:
        return {"ok": False, "detail": str(e)}


# ==========================================
# 🔔 মুভি অ্যালার্ট নোটিফায়ার (নতুন ফিচার): ইউজার মিনি-অ্যাপে আসন্ন মুভিতে "Alert দিন" চাপলে
# movie_alerts-এ চাবি জমা হয়। নতুন মুভি আপলোড হতেই টাইটেল মিলিয়ে (নরমালাইজ + fuzzy-match)
# যাদের অ্যালার্ট অন ছিল তাদের বটে মেসেজ + Watch Now বাটন যায় — এক ইউজার একবারই।
# ==========================================
def _norm_title(t):
    try: return re.sub(r'\s+', ' ', str(t or '').strip().lower())
    except Exception: return str(t or '').strip().lower()

async def notify_alert_users(title, movie_id=None):
    try:
        norm = _norm_title(title)
        if not norm: return 0
        alerts = await db.movie_alerts.find({}).to_list(500)
        sent = 0
        for a in alerts:
            an = _norm_title(a.get("title"))
            if not an: continue
            ratio = difflib.SequenceMatcher(None, norm, an).ratio()
            matched = (norm == an) or (an in norm) or (norm in an) or ratio >= 0.82
            if not matched: continue
            try:
                # 🎯 প্রাইভেট-অ্যালার্ট: web_app ?open= বাটন → ট্যাপ করলেই মিনি-অ্যাপ **সরাসরি ওই মুভির পেজে**
                # খুলে যাবে (হোমে নয়); APP_URL না থাকলে startapp-ডিপ-লিংক ফলব্যাক।
                # 📢 মেইন চ্যানেল বাটনও যোগ (মালিকের নির্দেশ: "মেইন চ্যানেলের লিঙ্ক সব জায়গায় হবে")।
                if APP_URL and movie_id:
                    watch_btn = types.InlineKeyboardButton(text="🎬 এখনই দেখুন", web_app=types.WebAppInfo(url=f"{APP_URL}?open={movie_id}"))
                else:
                    deep = f"https://t.me/{BOT_USERNAME}?startapp={movie_id}" if movie_id else (APP_URL or f"https://t.me/{BOT_USERNAME}")
                    watch_btn = types.InlineKeyboardButton(text="🎬 এখনই দেখুন", url=deep)
                kb = types.InlineKeyboardMarkup(inline_keyboard=[[watch_btn], [types.InlineKeyboardButton(text="🚀 Join Channel", url=MAIN_CHANNEL_URL)]])
                alert_text = f"🔔 <b>রিলিজ অ্যালার্ট!</b>\n\n🎉 আপনি যে মুভিটার জন্য অপেক্ষা করছিলেন সেটা এসে গেছে!\n\n🎬 <b>{title}</b>\n\nনিচের বাটনে ট্যাপ করে এখনই দেখুন 👇"
                # 🖼 পোস্টারসহ অ্যালার্ট (মালিকের ৫ম রাউন্ডের নির্দেশ — রেফারেন্স বটেরটায় পোস্টার নেই, আমাদেরটায় থাকবে):
                # আপলোড হওয়া মুভির photo_id নিয়ে ছবিসহ পাঠানো হয়; ব্যর্থ হলে/না থাকলে আগের মতো টেক্সট যায়।
                # Watch Now (web_app ?open=) → মিনি-অ্যাপে সরাসরি ওই মুভির পোস্টার/ডাউনলোড পেজ।
                photo_id = None
                try:
                    if movie_id and ObjectId.is_valid(str(movie_id)):
                        _mdoc = await db.movies.find_one({"_id": ObjectId(movie_id)}, {"photo_id": 1})
                        photo_id = (_mdoc or {}).get("photo_id") or None
                    if not photo_id:
                        _mdoc = await db.movies.find_one({"title": title, "photo_id": {"$nin": [None, ""]}}, {"photo_id": 1})
                        photo_id = (_mdoc or {}).get("photo_id") or None
                except Exception: photo_id = None
                psent = False
                if photo_id:
                    try:
                        await bot.send_photo(a["uid"], photo=photo_id, caption=alert_text, parse_mode="HTML", reply_markup=kb)
                        psent = True
                    except Exception: psent = False
                if not psent:
                    await bot.send_message(a["uid"], alert_text, parse_mode="HTML", reply_markup=kb, disable_web_page_preview=True)
                sent += 1
            except Exception: pass
            try: await db.movie_alerts.delete_one({"_id": a["_id"]})
            except Exception: pass
        if sent: print(f"🔔 Alert sent to {sent} user(s) for '{title}'")
        return sent
    except Exception as e:
        print(f"alert notify error: {e}")
        return 0

async def init_bot_commands():
    """📋 ইউজার-কমান্ড মেনু (মালিকের ৯ম রাউন্ড, স্ক্রিনশট-৩): বটের মেনু-বাটনে ইউজার-কমান্ড দেখাবে —
    /start + /refer (রেফার-প্যানেল)। অ্যাডমিন-কমান্ড ইচ্ছা করে বাদ — ইউজাররা দেখবে না; তালিকা পরে বাড়ানো যাবে।"""
    await bot.set_my_commands([
        types.BotCommand(command="start", description="🚀 বট চালু করুন"),
        types.BotCommand(command="refer", description="👥 রেফার লিঙ্ক — কয়েন জিতুন"),
    ])
    print("✅ ইউজার-কমান্ড মেনু সেট হয়েছে (/start, /refer)")

# ==========================================
# 11. Main Application Startup
# ==========================================
async def start():
    # 🛡️ বুট ক্র্যাশ-প্রুফ: ডাটাবেজ/কনফিগ লোডে কোনো ভুল হলেও বট মরবে না — লগে কারণ দেখাবে,
    # বট উঠে যাবে আর /start সহ সব কমান্ড কাজ করবে (আগে এই ধাপে এরর হলে পুরো বট বন্ধ হয়ে যেত)
    for _name, _coro in (("db-init", init_db()), ("admins", load_admins()), ("banned", load_banned_users()), ("ads-seed", seed_default_ads()), ("log-channel", load_log_channel()), ("cmd-menu", init_bot_commands())):
        try: await _coro
        except Exception as e: print(f"⚠️ Startup step '{_name}' failed — বট তবুও চলবে: {e}")
    port = int(os.getenv("PORT", 8000))
    config = uvicorn.Config(app, host="0.0.0.0", port=port, loop="asyncio")
    server = uvicorn.Server(config)
    asyncio.create_task(auto_delete_worker())

    # 🔄 পোলিং-সুপারভাইজার: নেটওয়ার্ক খারাপ/অন্য কোথাও টোকেন কনফ্লিক্ট হলেও বট নিজে থেকে
    # ১০ সেকেন্ড পর আবার polling চালু করে — তাই /start একদিনের জন্যও মরে থাকবে না
    # 🛡️ drop_pending_updates শুধু প্রথম বুটে True — রিস্টার্টের পর পুরনো আপডেট-রিপ্লে হয়ে
    # "প্রম্পট দুইবার আসা"/ডুপ্লিকেট মেসেজ বাগ আটকায়। ফ্ল্যাপ-রিট্রাইতে False — নাহলে
    # নেটওয়ার্ক-ঝামেলার সময় ইউজারদের আসল মেসেজ হারিয়ে যেত।
    async def polling_supervisor():
        _first_boot = True
        while True:
            try:
                await bot.delete_webhook(drop_pending_updates=_first_boot)
                print("✅ Polling চালু — /start সহ সব কমান্ড এখন কাজ করবে।")
                await dp.start_polling(bot, drop_pending_updates=_first_boot)
                break
            except Exception as e:
                print(f"⚠️ Polling বন্ধ হয়েছিল ({e}) → ১০ সেকেন্ড পর আবার চালু হচ্ছে...")
                _first_boot = False
                await asyncio.sleep(10)

    await asyncio.gather(server.serve(), polling_supervisor())

if __name__ == "__main__": 
    loop = asyncio.get_event_loop()
    loop.run_until_complete(start())
