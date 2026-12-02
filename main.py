import os
import asyncio
import datetime
import uvicorn
import time
import aiohttp
import hmac
import hashlib
import urllib.parse
import secrets
import json
import math
import re
import html as html_mod  # 📝 চ্যানেল পোস্টের এরর টেক্সট/টাইটেল HTML-safe করার জন্য

# ==========================================
# 🛑 FIX FOR EVENT LOOP ERROR
# ==========================================
try:
    asyncio.get_running_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())
# ==========================================

from fastapi import FastAPI, Body, Request, Depends, HTTPException, status
from fastapi.responses import HTMLResponse, StreamingResponse, RedirectResponse
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import HTTPBasic, HTTPBasicCredentials

from aiogram import Bot, Dispatcher, types, F
from aiogram.filters import Command, StateFilter
from aiogram.utils.keyboard import InlineKeyboardBuilder
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import StatesGroup, State
from aiogram.fsm.storage.memory import MemoryStorage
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
    "https://asiafilm.org/4/7ef304669bcfc15f3404e1a5e5dcf1ba",   # Adsterra Direct Link 1
    "https://asiafilm.org/4/dd496e8de5fdbe10f2ccf3defc93c342",   # Adsterra Direct Link 2
    "https://uplcm.com/4/12080503",                              # Monetag Direct Link
]
DEFAULT_ADULT_DIRECT_LINKS = [
    "https://auctionr.org/4/1b6df569ebc094e3e8e592d2fd017b4f",   # Adult Direct Link 1
    "https://auctionr.org/4/ef5b10414fe8fdd3f602e74bcdd4225c",   # Adult Direct Link 2
]
# 🔁 রোটেশন টাইম: প্রতি ৩০ মিনিটে অ্যাক্টিভ ডাইরেক্ট লিংক নিজে নিজে বদলাবে
ROTATION_SECONDS = 1800

def pick_active_link(links):
    """⏱️ সময়ভিত্তিক রোটেশন — প্রতি ৩০ মিনিটে লিস্টের পরের লিংকটি 'অ্যাক্টিভ' হয় (সার্ভার-সাইড, সবার জন্য একই)।"""
    if not links: return None
    try: return links[math.floor(time.time() / ROTATION_SECONDS) % len(links)]
    except Exception: return links[0]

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

bot = Bot(token=TOKEN)
dp = Dispatcher(storage=MemoryStorage())
app = FastAPI()
security = HTTPBasic()

app.add_middleware(
    CORSMiddleware, 
    allow_origins=["*"], 
    allow_credentials=True, 
    allow_methods=["*"], 
    allow_headers=["*"]
)

client = AsyncIOMotorClient(MONGO_URL)
db = client['movie_database']

admin_cache = set([OWNER_ID]) 
banned_cache = set() 

CATEGORIES = ["Bangla", "Bangla Dubbed", "Hindi Dubbed", "Hollywood", "K-Drama", "Anime", "Horror", "Web Series", "Adult Content"]

# 🎬 সিরিজের এপিসোড ন্যাচারাল সর্ট: EP 1, EP 2, ... EP 10 (আগে টেক্সট-সর্টে "EP 10" আগে আসত, "EP 2" পরে)
# কোয়ালিটি ফিল্ডে প্রথম সংখ্যাটা ধরে সর্ট — সংখ্যা না থাকলে সবার শেষে (টেক্সট অনুযায়ী)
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
# ইউজারের ব্রাউজার থেকে অতিরিক্ত কোনো রিকোয়েস্ট লাগে না (ব্যান্ডউইথ সেভিং সিস্টেম অক্ষত)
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
    waiting_for_cats = State()
    waiting_for_upc_photo = State()
    waiting_for_upc_title = State()
    waiting_for_upc_date = State()
    waiting_for_photoid = State()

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
    # 🏷️ সিরিজ ট্যাগ (NEW/END): টাইটেল-ভিত্তিক ট্যাগ কালেকশন — এক টাইটেলে একটাই ট্যাগ
    await db.series_tags.create_index("title", unique=True)

# 💰 অ্যাড সেটিং সিড: DB খালি থাকলে ডিফল্ট Adsterra/Monetag লিংক + সেটিং বসিয়ে দেয়
# (অ্যাডমিন নিজে লিংক বসালে তার লিংকই থাকবে, ওভাররাইট করবে না)
async def seed_default_ads():
    try:
        dl_cfg = await db.settings.find_one({"id": "direct_links"})
        if not dl_cfg or not dl_cfg.get("links"):
            await db.settings.update_one({"id": "direct_links"}, {"$set": {"links": DEFAULT_DIRECT_LINKS}}, upsert=True)
            print(f"💰 Seeded {len(DEFAULT_DIRECT_LINKS)} default direct ad links.")
        adl_cfg = await db.settings.find_one({"id": "adult_direct_links"})
        if not adl_cfg or not adl_cfg.get("links"):
            await db.settings.update_one({"id": "adult_direct_links"}, {"$set": {"links": DEFAULT_ADULT_DIRECT_LINKS}}, upsert=True)
            print(f"🔴 Seeded {len(DEFAULT_ADULT_DIRECT_LINKS)} default adult direct links.")
        defaults = {"ad_count": 1, "ad_wait": 10, "bcast_del_hours": 72, "series_per_page": 10}
        for key, val in defaults.items():
            cfg = await db.settings.find_one({"id": key})
            if not cfg:
                await db.settings.update_one({"id": key}, {"$set": {"value": val}}, upsert=True)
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

# 🩺 লগ (লক) চ্যানেল হেলথ-চেক: বট স্টার্ট হলেই চ্যানেলে পোস্ট করার ক্ষমতা আছে কিনা চেক করে —
# বট অ্যাডমিন না হলে / Post Messages পারমিশন না থাকলে OWNER-কে সাথে সাথে ওয়ার্নিং যাবে
# (আগে সমস্যাটা বোঝা যেত না — পোস্ট ফেল হলে বট চুপচাপ পার করে দিত)
async def check_log_channel():
    if not LOG_CHANNEL_ID: return
    try:
        me = await bot.me()
        admins = await bot.get_chat_administrators(LOG_CHANNEL_ID)
        mine = next((a for a in admins if a.user and a.user.id == me.id), None)
        if mine is None:
            warn = (f"⚠️ <b>লগ (লক) চ্যানেলে বট অ্যাডমিন না!</b>\n\n"
                    f"🆔 চ্যানেল: <code>{LOG_CHANNEL_ID}</code>\n\n"
                    f"🔧 বটকে ওই চ্যানেলে <b>অ্যাডমিন</b> বানান (Post Messages পারমিশন দিন) — নাহলে মুভি আপলোড করলেও লক চ্যানেলে পোস্ট যাবে না।\n\n🧪 টেস্ট করতে: /testlog")
        elif mine.status != "creator" and not getattr(mine, "can_post_messages", False):
            warn = (f"⚠️ <b>লগ (লক) চ্যানেলে বটের 'Post Messages' পারমিশন নেই!</b>\n\n"
                    f"🆔 চ্যানেল: <code>{LOG_CHANNEL_ID}</code>\n\n"
                    f"🔧 চ্যানেল অ্যাডমিন প্যানেল থেকে বটকে Post Messages পারমিশন দিন।\n\n🧪 টেস্ট করতে: /testlog")
        else:
            print(f"✅ Log channel health check OK: {LOG_CHANNEL_ID} (bot is admin with post permission)")
            return
        print(warn)
        try:
            await bot.send_message(OWNER_ID, warn, parse_mode="HTML")
        except: pass
    except Exception as e:
        try:
            await bot.send_message(OWNER_ID,
                f"⚠️ <b>লগ (লক) চ্যানেল চেক করা গেল না!</b>\n\n🆔 চ্যানেল: <code>{LOG_CHANNEL_ID}</code>\n"
                f"কারণ: <code>{html_mod.escape(str(e))}</code>\n\n"
                f"🔧 বটকে ওই চ্যানেলে অ্যাডমিন বানান, অথবা /setlogchannel দিয়ে সঠিক চ্যানেল সেট করুন।\n🧪 টেস্ট করতে: /testlog",
                parse_mode="HTML")
        except: pass

# স্টার্টআপ ইভেন্ট
@app.on_event("startup")
async def on_startup():
    await init_db()
    await load_admins()
    await load_banned_users()
    await seed_default_ads()
    await load_log_channel()
    await check_log_channel()  # 🩺 লগ (লক) চ্যানেল ঠিক আছে কিনা স্টার্টআপেই চেক
    asyncio.create_task(auto_delete_worker())
    asyncio.create_task(broadcast_queue_worker())
    asyncio.create_task(auto_lock_worker())
    asyncio.create_task(self_pinger()) # ✅ এই লাইনটা যোগ করো

# ==========================================
# 6. Telegram Bot Commands
# ==========================================
@dp.message(Command("start"))
async def start_cmd(message: types.Message, state: FSMContext):
    uid = message.from_user.id
    if uid in banned_cache:
        return await message.answer("🚫 আপনাকে ব্যান করা হয়েছে।", parse_mode="HTML")

    await state.clear()
    now = datetime.datetime.utcnow()
    args = message.text.split(" ")
    payload = args[1].strip() if len(args) > 1 else ""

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
                    await db.pending_files.delete_one({"_id": pending["_id"]})
            else:
                # মুভিটি আর DB-তে নেই → পেন্ডিং রেকর্ড মুছে ফেলা হলো
                await db.pending_files.delete_one({"_id": pending["_id"]})

    user = await db.users.find_one({"user_id": uid})

    if not user:
        if len(args) > 1 and args[1].startswith("ref_"):
            try:
                referrer_id = int(args[1].split("_")[1])
                if referrer_id != uid:
                    await db.users.update_one({"user_id": referrer_id}, {"$inc": {"refer_count": 1}})
                    ref_user = await db.users.find_one({"user_id": referrer_id})
                    if ref_user and ref_user.get("refer_count", 0) % 5 == 0:
                        current_vip = ref_user.get("vip_until", now)
                        if current_vip < now: current_vip = now
                        await db.users.update_one({"user_id": referrer_id}, {"$set": {"vip_until": current_vip + datetime.timedelta(days=1)}})
                        try: await bot.send_message(referrer_id, "🎉 ৫ জন রেফারের জন্য ২৪ ঘণ্টা VIP!", parse_mode="HTML")
                        except: pass
            except: pass
        await db.users.insert_one({"user_id": uid, "first_name": message.from_user.first_name, "joined_at": now, "refer_count": 0, "coins": 0, "last_checkin": now - datetime.timedelta(days=2), "vip_until": now - datetime.timedelta(days=1)})
    else:
        await db.users.update_one({"user_id": uid}, {"$set": {"first_name": message.from_user.first_name}})

    tg_cfg = await db.settings.find_one({"id": "tg_link"})
    tg_link = tg_cfg.get("url", "https://t.me/addlist/MwbWNafSFK4yZjhl") if tg_cfg else "https://t.me/addlist/MwbWNafSFK4yZjhl"
    link_18 = "https://t.me/+W5V9-mn08jMyYTE1"

    kb = [
        [types.InlineKeyboardButton(text="🎬 Watch Now", web_app=types.WebAppInfo(url=APP_URL))],
        [types.InlineKeyboardButton(text="🚀 Join Channel", url=tg_link), types.InlineKeyboardButton(text="🔴 18+ Channel", url=link_18)]
    ]

    # 🔗 ডিপ-লিংক (?start=<movie_id>) দিয়ে এসেছে কিন্তু পেন্ডিং ডেলিভারি হয়নি →
    # Watch Now বাটন সরাসরি ওই মুভির ডাউনলোড পেজ খুলবে (অ্যাড ফ্লো অপরিবর্তিত থাকবে)
    if payload and ObjectId.is_valid(payload) and not delivered and APP_URL:
        kb[0] = [types.InlineKeyboardButton(text="🎬 Watch Now", web_app=types.WebAppInfo(url=f"{APP_URL}?open={payload}"))]

    markup = types.InlineKeyboardMarkup(inline_keyboard=kb)

    text = f"👋 <b>স্বাগতম {message.from_user.first_name}!</b>\n\n🎬 Movie Box জগতে আপনাকে স্বাগতম। নিচের বাটনে ক্লিক করে মুভি উপভোগ করুন।"
    if delivered:
        text = "✅ <b>আপনার ফাইল সফলভাবে ডেলিভারি হয়েছে — উপরে চেক করুন! 🎉</b>\n\n" + text
    if uid in admin_cache: text += "\n\n⚙️ <b>অ্যাডমিন মোড অন.</b>"
    await message.answer(text, reply_markup=markup, parse_mode="HTML")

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

@dp.message(lambda m: m.chat.type == "private" and m.from_user.id not in admin_cache)
async def handle_user_messages(m: types.Message):
    if m.content_type not in ['text']:
        await m.answer("⚠️ দুঃখিত! আমি শুধুমাত্র টেক্সট মেসেজ গ্রহণ করি।\n\n🎬 মুভি দেখতে নিচের 'Watch Now' বাটনে ক্লিক করুন।", parse_mode="HTML")
        return
    try:
        builder = InlineKeyboardBuilder()
        builder.button(text="✍️ রিপ্লাই", callback_data=f"reply_{m.from_user.id}")
        await bot.send_message(OWNER_ID, f"📩 <a href='tg://user?id={m.from_user.id}'>{m.from_user.first_name}</a>:\n\n{m.text}", parse_mode="HTML", reply_markup=builder.as_markup())
    except: pass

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

@dp.message(Command("setseriespage"))
async def set_series_page(m: types.Message):
    # 🎬 সিরিজ পেজিনেশন: প্রতি পেজে কতগুলো এপিসোড দেখাবে (ওয়েব অ্যাপ + অ্যাডমিন প্যানেল — দুই জায়গা থেকেই কন্ট্রোল)
    if m.from_user.id not in admin_cache: return
    args = (m.text or "").split()
    if len(args) < 2:
        cfg = await db.settings.find_one({"id": "series_per_page"}); cur = int(cfg.get("value", 10)) if cfg else 10
        return await m.answer(f"🎬 <b>সিরিজ পেজিনেশন সেটিং</b>\n\n📄 প্রতি পেজে এপিসোড: <b>{cur}</b>\n\n✍️ বদলাতে: <code>/setseriespage 10</code> (১ থেকে ৫০ পর্যন্ত — ৫/১০/১৫/২০ যা খুশি)\n🌐 অ্যাডমিন প্যানেলেও সেট করা যায়।", parse_mode="HTML")
    try: v = int(args[1])
    except: return await m.answer("⚠️ সংখ্যা দিন — যেমন: <code>/setseriespage 10</code>", parse_mode="HTML")
    if not 1 <= v <= 50: return await m.answer("⚠️ ১ থেকে ৫০ এর মধ্যে দিন! (পেজে খুব বেশি এপিসোড দিলে পেজ ভারী হয়ে যায়)", parse_mode="HTML")
    await db.settings.update_one({"id": "series_per_page"}, {"$set": {"value": v}}, upsert=True)
    await m.answer(f"✅ সেভ হয়েছে! এখন থেকে সিরিজে প্রতি পেজে <b>{v}</b> গোটা এপিসোড দেখাবে — ইউজাররা পেজ সুইচ করে বাকিগুলো দেখবে।", parse_mode="HTML")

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
            "🆕 <b>NEW</b> = নতুন যোগ হয়েছে — কার্ড ও নতুন এপিসোডের বাটনে সবুজ ব্যাজ\n"
            "🏁 <b>END</b> = সিরিজ শেষ — কার্ড ও শেষ এপিসোডের বাটনে হলুদ ব্যাজ\n\n"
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
    bd_cfg = await db.settings.find_one({"id": "bcast_del"}); bdel = bd_cfg.get("value", 72) if bd_cfg else 72
    bdel_text = "অফ (কখনো ডিলিট হবে না)" if bdel == 0 else f"{bdel} ঘণ্টা"
    active_now = pick_active_link(links) or "—"
    active_adult_now = pick_active_link(alinks) or "—"
    text = (f"💰 <b>বর্তমান অ্যাড সেটিংস</b>\n\n"
            f"🔗 সাধারণ ডাইরেক্ট লিংক: <b>{len(links)}</b>টি\n"
            f"🔴 ১৮+ ডাইরেক্ট লিংক: <b>{len(alinks)}</b>টি\n"
            f"🔁 রোটেশন: প্রতি <b>৩০ মিনিটে</b> অ্যাক্টিভ লিংক অটো-চেঞ্জ\n"
            f"▶️ এখন অ্যাক্টিভ (সাধারণ): <code>{active_now}</code>\n"
            f"▶️ এখন অ্যাক্টিভ (১৮+): <code>{active_adult_now}</code>\n"
            f"🎯 প্রতি আনলকে অ্যাড সংখ্যা: <b>{ad_count}</b>টি\n"
            f"⏱️ প্রতি অ্যাডে অপেক্ষার সময়: <b>{ad_wait} সেকেন্ড</b>\n"
            f"📢 ব্রডকাস্ট অটো-ডিলিট: <b>{bdel_text}</b>\n\n"
            f"<i>কমান্ড: /addlink, /dellink, /addadultlink, /setadcount, /setadwait, /setbcastdel</i>")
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
        await m.answer(f"✅ অ্যাড অপেক্ষার সময় <b>{sec} সেকেন্ড</b> এ সেট হয়েছে।", parse_mode="HTML")
    except: await m.answer("⚠️ /setadwait 10 (সেকেন্ড লিখুন, সর্বনিন্ম ৫)", parse_mode="HTML")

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
        await db.users.update_one({"user_id": target_uid}, {"$set": {"vip_until": current_vip + datetime.timedelta(days=days)}})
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
# 7.5 Single Movie Upload
# ==========================================
@dp.message(F.content_type.in_({'video', 'document'}), lambda m: m.from_user.id in admin_cache)
async def receive_movie_file(m: types.Message, state: FSMContext):
    current_state = await state.get_state()
    if current_state is not None:
        await m.answer("⚠️ আপনি অন্য একটি প্রসেসে আটকে আছেন! আগে /cancel করুন।", parse_mode="HTML")
        return
    fid = m.video.file_id if m.video else m.document.file_id
    ftype = "video" if m.video else "document"
    await state.set_state(AdminStates.waiting_for_photo)
    await state.update_data(file_id=fid, file_type=ftype, categories=[])
    await m.answer("✅ ফাইল পেয়েছি! এবার মুভির <b>পোস্টার/ছবি</b> পাঠান (পোস্টার ছাড়া আপলোড করতে চাইলে <b>/skip</b> লিখুন)।", parse_mode="HTML")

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
    await state.update_data(title=m.text.strip())
    await state.set_state(AdminStates.waiting_for_quality)
    await m.answer("✅ এবার <b>এপিসোড বা কোয়ালিটি</b> লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_title)
async def fallback_title(m: types.Message):
    await m.answer("⚠️ দয়া করে <b>মুভির নাম (টেক্সট)</b> লিখুন। অথবা /cancel লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_quality, F.text)
async def receive_movie_quality(m: types.Message, state: FSMContext):
    await state.update_data(quality=m.text.strip())
    await state.set_state(AdminStates.waiting_for_year)
    await m.answer("✅ এবার <b>রিলিজ সাল</b> লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_quality)
async def fallback_quality(m: types.Message):
    await m.answer("⚠️ দয়া করে <b>কোয়ালিটি (টেক্সট)</b> লিখুন। অথবা /cancel লিখুন।", parse_mode="HTML")

@dp.message(AdminStates.waiting_for_year, F.text)
async def receive_movie_year(m: types.Message, state: FSMContext):
    await state.update_data(year=m.text.strip())
    await state.set_state(AdminStates.waiting_for_cats)
    
    builder = InlineKeyboardBuilder()
    for index, cat in enumerate(CATEGORIES): 
        builder.button(text=cat, callback_data=f"selcat_{index}")
    builder.button(text="✅ Done", callback_data="cats_done")
    builder.adjust(2) 
    await m.answer("✅ এবার <b>ক্যাটাগরি সিলেক্ট</b> করুন।", reply_markup=builder.as_markup(), parse_mode="HTML")

@dp.message(AdminStates.waiting_for_year)
async def fallback_year(m: types.Message):
    await m.answer("⚠️ দয়া করে <b>রিলিজ সাল (টেক্সট)</b> লিখুন। অথবা /cancel লিখুন।", parse_mode="HTML")

@dp.callback_query(AdminStates.waiting_for_cats, F.data.startswith("selcat_"))
async def process_category_selection(c: types.CallbackQuery, state: FSMContext):
    index = int(c.data.split("_")[1])
    cat = CATEGORIES[index]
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
    await c.message.edit_reply_markup(reply_markup=builder.as_markup())
    await c.answer()

@dp.callback_query(AdminStates.waiting_for_cats, F.data == "cats_done")
async def finish_category_selection(c: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    selected_cats = data.get("categories", [])
    if not selected_cats: return await c.answer("⚠️ অন্তত ১টি সিলেক্ট করুন!", show_alert=True)
    
    # state.clear() এখানে দেওয়া হলো না, কারণ নিচের বাটনে ক্লিক করার পর ডেটা লাগবে
    # ✅ বাটনগুলো এখন পরিষ্কার বাংলায় — কোন বাটনে লগ (লক) চ্যানেলে পোস্ট যায় সেটা সরাসরি বোঝা যায়
    builder = InlineKeyboardBuilder()
    builder.button(text="📝 লক চ্যানেলে পোস্ট (No Broadcast)", callback_data="action_log_only")
    builder.button(text="🚀 লক চ্যানেলে পোস্ট + সবাইকে ব্রডকাস্ট", callback_data="action_new_bcast")
    builder.button(text="➕ শুধু Web App-এ যোগ (কোনো পোস্ট না)", callback_data="action_add_file")
    builder.adjust(1)
    await c.message.edit_text(
        "✅ সব তথ্য নেওয়া হয়েছে!\n\n👇 এখন আপনি কি করতে চান তা নিচের যেকোনো একটি বাটনে ক্লিক করে নির্বাচন করুন:\n\n"
        "📝 <b>লক চ্যানেলে পোস্ট</b> → লগ (লক) চ্যানেলে মুভির পোস্ট যাবে, ব্রডকাস্ট হবে না\n"
        "🚀 <b>লক চ্যানেলে পোস্ট + ব্রডকাস্ট</b> → লক চ্যানেলে পোস্ট + সব ইউজারকে নোটিফিকেশন\n"
        "➕ <b>শুধু Web App-এ যোগ</b> → শুধু ওয়েব অ্যাপে যুক্ত হবে, কোনো পোস্ট/ব্রডকাস্ট হবে না",
        reply_markup=builder.as_markup(),
        parse_mode="HTML"
    )
    await c.answer()


# 📝 লগ (লক) চ্যানেলে পোস্ট বানানোর হেল্পার (Log Only এবং Broadcast & Log দুটোতেই ব্যবহার হয়)
# ⚠️ মূল ফিক্স: টেলিগ্রামের নিয়ম অনুযায়ী চ্যানেল/গ্রুপের পোস্টে web_app বাটন দেওয়া যায় না (শুধু প্রাইভেট চ্যাটে চলে)।
# আগের কোডে web_app বাটনসহ পোস্ট পাঠালে Telegram "Bad Request: BUTTON_TYPE_INVALID" এরর দিত →
# পোস্ট চুপচাপ ফেল হতো (কনসোলে শুধু প্রিন্ট হতো), অথচ বট অ্যাডমিনকে "লগ চ্যানেলে পোস্ট হয়েছে" বলত।
# এখন চ্যানেলের পোস্টে সাধারণ url বাটন (বট ডিপ-লিংক) ব্যবহার হয় + ফেল হলে বাটন ছাড়া রিট্রাই + ফলাফল রিটার্ন হয়।
# রিটার্ন: (সফল হলো কিনা, ফেল হলে কারণ)
async def send_log_post(data, selected_cats, movie_id):
    if not LOG_CHANNEL_ID: return False, "লগ চ্যানেল আইডি (LOG_CHANNEL_ID) সেট করা নেই — /setlogchannel দিন"
    try:
        title_s = html_mod.escape(str(data['title']))
        quality_s = html_mod.escape(str(data['quality']))
        log_text = f"🎬 <b>New Movie Uploaded</b>\n\n🏷 Title: <b>{title_s}</b>\n📺 Quality: <b>{quality_s}</b>\n📅 Year: <b>{html_mod.escape(str(data.get('year', 'N/A')))}</b>\n📂 Categories: {', '.join(selected_cats)}\n\n👤 Uploaded by Admin"
        # ✅ চ্যানেল-সেফ Watch Now বাটন: web_app বাদ → বট ডিপ-লিংক url বাটন —
        # ইউজার চাপলে বটে যাবে → START চাপলে সরাসরি ওই মুভির ওয়েব অ্যাপ পেজ (?open=<movie_id>) খুলবে
        if movie_id:
            watch_btn = [types.InlineKeyboardButton(text="🎬 Watch Now", url=f"https://t.me/{BOT_USERNAME}?start={movie_id}")]
        elif APP_URL:
            watch_btn = [types.InlineKeyboardButton(text="🎬 Watch Now", url=APP_URL)]
        else:
            watch_btn = [types.InlineKeyboardButton(text="🎬 Watch Now", url=f"https://t.me/{BOT_USERNAME}?start=new")]
        log_kb = [
            watch_btn,
            [types.InlineKeyboardButton(text="📥 ডাউনলোড কিভাবে করবেন", url="https://t.me/SakibMovieBox/62")],
            [types.InlineKeyboardButton(text="📝 Request Movie", url="https://t.me/requestmoviebox")]
        ]
        log_markup = types.InlineKeyboardMarkup(inline_keyboard=log_kb)
        # 🆗 পোস্টার ছাড়া আপলোড হলে ছবির বদলে টেক্সট পোস্ট যাবে
        try:
            if data.get("photo_id"):
                await bot.send_photo(LOG_CHANNEL_ID, photo=data["photo_id"], caption=log_text, parse_mode="HTML", reply_markup=log_markup)
            else:
                await bot.send_message(LOG_CHANNEL_ID, log_text, parse_mode="HTML", reply_markup=log_markup)
            return True, None
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
            try:
                if data.get("photo_id"):
                    await bot.send_photo(LOG_CHANNEL_ID, photo=data["photo_id"], caption=log_text, parse_mode="HTML", reply_markup=log_markup)
                else:
                    await bot.send_message(LOG_CHANNEL_ID, log_text, parse_mode="HTML", reply_markup=log_markup)
                return True, None
            except Exception as e2:
                print(f"Log post retry error: {e2}")
                return False, str(e2)
        except TelegramAPIError as e:
            # 🛡️ ব্যাকআপ: কোনো কারণে বাটনসহ পোস্ট ফেল হলে বাটন ছাড়া পোস্ট করার চেষ্টা — চ্যানেলে পোস্ট যাওয়াটাই আসল
            print(f"Log post with buttons failed, retrying without buttons: {e}")
            try:
                no_btn_text = log_text + f"\n\n▶️ মুভি দেখতে বটে যান: https://t.me/{BOT_USERNAME}"
                if data.get("photo_id"):
                    await bot.send_photo(LOG_CHANNEL_ID, photo=data["photo_id"], caption=no_btn_text, parse_mode="HTML")
                else:
                    await bot.send_message(LOG_CHANNEL_ID, no_btn_text, parse_mode="HTML")
                return True, None
            except Exception as e2:
                print(f"Log post retry (no buttons) error: {e2}")
                return False, str(e2)
    except Exception as e:
        print(f"Log post error: {e}")
        return False, str(e)


# নতুন মুভি হিসেবে ব্রডকাস্ট করার ফাংশন (DB + লগ পোস্ট + সব ইউজারকে নোটিফিকেশন)
# ✅ ফিক্স: লগ চ্যানেল পোস্টের ফলাফল এখন সত্যি দেখানো হয় (ফেল হলে কারণ + সমাধানসহ)
@dp.callback_query(F.data == "action_new_bcast")
async def action_new_broadcast(c: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    selected_cats = data.get("categories", [])
    await state.clear()
    
    movie_id = (await db.movies.insert_one({"title": data["title"], "quality": data["quality"], "photo_id": data["photo_id"], "file_id": data["file_id"], "file_type": data["file_type"], "year": data.get("year", "N/A"), "categories": selected_cats, "clicks": 0, "created_at": datetime.datetime.utcnow()})).inserted_id
    
    ok, err = await send_log_post(data, selected_cats, str(movie_id))
    if ok:
        log_report = "📝 ✅ <b>লগ (লক) চ্যানেলে পোস্ট হয়েছে।</b>"
    else:
        log_report = ("⚠️ ❌ <b>লগ (লক) চ্যানেলে পোস্ট ফেল:</b> <code>" + html_mod.escape(str(err)) + "</code>\n"
                      "🔧 বটকে লগ চ্যানেলে অ্যাডমিন বানান (Post Messages), তারপর /testlog দিয়ে টেস্ট করুন।")
    emoji = "🎉" if ok else "⚠️"
    await c.message.edit_text(
        f"{emoji} <b>{html_mod.escape(str(data['title']))} [{html_mod.escape(str(data['quality']))}]</b> সফলভাবে যুক্ত হয়েছে!\n\n{log_report}\n\n⏳ <b>ব্রডকাস্ট কিউতে যোগ করা হয়েছে...</b>\nআপনি চাইলে আরও মুভি আপলোড করতে পারেন, বট একটি একটি করে ইউজারদের কাছে মেসেজ পাঠাবে।",
        parse_mode="HTML")
    
    await broadcast_queue.put({"data": data, "selected_cats": selected_cats, "admin_id": c.from_user.id, "movie_id": str(movie_id)})
    await c.answer("🚀 ব্রডকাস্ট শুরু হচ্ছে...")


# 📝 শুধু লগ (লক) চ্যানেলে পোস্ট হবে (DB-তে মুভি যুক্ত হবে, কিন্তু কোনো ব্রডকাস্ট হবে না)
# ✅ ফিক্স: আগে পোস্ট ফেল হলেও বট আগেই "লগ চ্যানেলে পোস্ট হয়েছে" লিখে দিত — এখন আসল পোস্ট হওয়ার পরেই
# ফলাফল অনুযায়ী রিপোর্ট দেখায় (ফেল হলে কারণ + সমাধানসহ)।
@dp.callback_query(F.data == "action_log_only")
async def action_log_only(c: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    selected_cats = data.get("categories", [])
    await state.clear()
    
    movie_id = (await db.movies.insert_one({"title": data["title"], "quality": data["quality"], "photo_id": data["photo_id"], "file_id": data["file_id"], "file_type": data["file_type"], "year": data.get("year", "N/A"), "categories": selected_cats, "clicks": 0, "created_at": datetime.datetime.utcnow()})).inserted_id
    
    ok, err = await send_log_post(data, selected_cats, str(movie_id))
    if ok:
        result_text = "📝 ✅ <b>লগ (লক) চ্যানেলে পোস্ট হয়েছে!</b>"
    else:
        result_text = ("⚠️ ❌ <b>লগ (লক) চ্যানেলে পোস্ট ফেল হয়েছে!</b>\n"
                       f"কারণ: <code>{html_mod.escape(str(err))}</code>\n\n"
                       "🔧 <b>সমাধান:</b> বটকে লগ চ্যানেলে <b>অ্যাডমিন</b> বানান (Post Messages পারমিশন দিন), তারপর /testlog দিয়ে টেস্ট করুন। চ্যানেল বদলাতে /setlogchannel।")
    emoji = "✅" if ok else "⚠️"
    await c.message.edit_text(
        f"{emoji} <b>{html_mod.escape(str(data['title']))} [{html_mod.escape(str(data['quality']))}]</b> সফলভাবে যুক্ত হয়েছে!\n\n{result_text}\n\n❌ কোনো ব্রডকাস্ট পাঠানো হয়নি।",
        parse_mode="HTML")
    await c.answer("📝 লগ পোস্ট হয়েছে!" if ok else "⚠️ লগ পোস্ট ফেল!", show_alert=not ok)


# শুধু ফাইল অ্যাড করার ফাংশন (কোনো ব্রডকাস্ট বা লগ হবে না)
@dp.callback_query(F.data == "action_add_file")
async def action_add_file_only(c: types.CallbackQuery, state: FSMContext):
    data = await state.get_data()
    selected_cats = data.get("categories", [])
    await state.clear()
    
    await db.movies.insert_one({"title": data["title"], "quality": data["quality"], "photo_id": data["photo_id"], "file_id": data["file_id"], "file_type": data["file_type"], "year": data.get("year", "N/A"), "categories": selected_cats, "clicks": 0, "created_at": datetime.datetime.utcnow()})
    
    await c.message.edit_text(f"✅ <b>{data['title']} [{data['quality']}]</b> সফলভাবে যুক্ত হয়েছে!\n\n❌ কোনো ব্রডকাস্ট বা লগ পোস্ট করা হয়নি। ফাইলটি শুধুমাত্র ওয়েব অ্যাপে যুক্ত হয়েছে।", parse_mode="HTML")
    await c.answer("✅ ফাইল অ্যাড হয়েছে!")

async def run_movie_broadcast(data, selected_cats, admin_id, movie_id=None):
    bcast_success = 0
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
    bcast_text = f"🆕 <b>New Movie Alert!</b>\n\n🎬 <b>{data['title']}</b>\n📺 Quality: <b>{data['quality']}</b>\n📅 Year: <b>{data.get('year', 'N/A')}</b>\n\n👇 এখনই দেখুন!"
    
    now = datetime.datetime.utcnow()
    # 📢 ব্রডকাস্ট মেসেজ অটো-ডিলিট (অ্যাডমিন /setbcastdel দিয়ে কন্ট্রোল করতে পারবে, 0 = অফ)
    bd_cfg = await db.settings.find_one({"id": "bcast_del"})
    bcast_hours = bd_cfg.get("value", 72) if bd_cfg else 72
    delete_at = now + datetime.timedelta(hours=bcast_hours) if bcast_hours > 0 else None
    
    # 🆗 পোস্টার ছাড়া আপলোড হলে ব্রডকাস্ট ছবির বদলে টেক্সট মেসেজ হিসেবে যাবে
    has_poster = bool(data.get("photo_id"))

    async for u in db.users.find():
        try:
            if has_poster:
                sent_msg = await bot.send_photo(u['user_id'], photo=data["photo_id"], caption=bcast_text, reply_markup=bcast_markup, parse_mode="HTML")
            else:
                sent_msg = await bot.send_message(u['user_id'], bcast_text, reply_markup=bcast_markup, parse_mode="HTML")
            if delete_at:
                await db.auto_delete.insert_one({"chat_id": u['user_id'], "message_id": sent_msg.message_id, "delete_at": delete_at})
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
                bcast_success += 1
            except: pass
        except: pass
        
    try:
        del_note = f"\n⏳ নোটিফিকেশনগুলো <b>{bcast_hours} ঘণ্টা</b> পর অটো-ডিলিট হবে।" if bcast_hours > 0 else ""
        await bot.send_message(admin_id, f"✅ <b>{data['title']}</b> এর ব্রডকাস্ট শেষ!\n\nসফলভাবে পাঠানো হয়েছে: <b>{bcast_success}</b> জনকে।{del_note}", parse_mode="HTML")
    except: pass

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

async def run_manual_broadcast(m, prog_msg, admin_id):
    total_users = await db.users.count_documents({})
    success = 0
    blocked = 0
    async for u in db.users.find():
        try: 
            await m.copy_to(chat_id=u['user_id'])
            success += 1
            await asyncio.sleep(0.05)
        except: 
            blocked += 1
            
    stats_text = f"✅ <b>Broadcast Complete!</b>\n\n👥 Total Users: <b>{total_users}</b>\n✅ Successful: <b>{success}</b>\n🚫 Blocked Users: <b>{blocked}</b>"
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
    if action == "approve":
        now = datetime.datetime.utcnow(); user = await db.users.find_one({"user_id": user_id})
        current_vip = user.get("vip_until", now) if user else now
        if current_vip < now: current_vip = now
        await db.users.update_one({"user_id": user_id}, {"$set": {"vip_until": current_vip + datetime.timedelta(days=days)}})
        await db.payments.update_one({"_id": ObjectId(pay_id)}, {"$set": {"status": "approved"}})
        await c.message.edit_text(c.message.text + "\n\n✅ <b>অ্যাপ্রুভ!</b>", parse_mode="HTML")
    else:
        await db.payments.update_one({"_id": ObjectId(pay_id)}, {"$set": {"status": "rejected"}})
        await c.message.edit_text(c.message.text + "\n\n❌ <b>রিজেক্ট!</b>", parse_mode="HTML")

# ==========================================
# 8. Web Admin Panel API & UI
# ==========================================
@app.get("/panel", response_class=HTMLResponse)
async def admin_panel_ui(auth: bool = Depends(verify_admin)):
    html_code = '''
    <!DOCTYPE html>
    <html lang="en">
    <head>
        <meta charset="UTF-8">
        <meta name="viewport" content="width=device-width, initial-scale=1.0">
        <title>Admin Panel - Movie Box</title>
        <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0/css/all.min.css">
        <style>
            body { font-family: 'Segoe UI', Tahoma, Geneva, Verdana, sans-serif; background: #0f172a; color: #cbd5e1; margin: 0; padding: 20px; }
            .header { text-align: center; margin-bottom: 30px; color: #fff; }
            .header h1 { margin: 0; font-size: 28px; background: linear-gradient(45deg, #ff416c, #ff4b2b); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
            .stats-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(200px, 1fr)); gap: 20px; margin-bottom: 40px; }
            .stat-card { background: #1e293b; padding: 20px; border-radius: 16px; border: 1px solid #334155; box-shadow: 0 4px 6px rgba(0,0,0,0.1); }
            .stat-card h3 { margin: 0 0 10px 0; font-size: 14px; color: #94a3b8; text-transform: uppercase; letter-spacing: 1px; }
            .stat-card .value { font-size: 32px; font-weight: 800; color: #fff; }
            .stat-card.users .value i { color: #3b82f6; } .stat-card.today-users .value i { color: #10b981; } .stat-card.clicks .value i { color: #f59e0b; } .stat-card.today-clicks .value i { color: #ef4444; }
            .stat-card.live-users { border-color: #10b981; } .stat-card.live-users .value { color: #10b981; }
            .table-container { background: #1e293b; border-radius: 16px; border: 1px solid #334155; overflow-x: auto; }
            .table-header { padding: 20px; border-bottom: 1px solid #334155; display: flex; justify-content: space-between; align-items: center; }
            .table-header h2 { margin: 0; color: #fff; font-size: 20px; }
            table { width: 100%; border-collapse: collapse; min-width: 600px; } th { text-align: left; padding: 15px; color: #94a3b8; font-size: 12px; text-transform: uppercase; letter-spacing: 1px; border-bottom: 1px solid #334155; } td { padding: 15px; border-bottom: 1px solid #334155; font-size: 14px; color: #e2e8f0; } tr:last-child td { border-bottom: none; } tr:hover { background: rgba(255,255,255,0.03); }
            .view-badge { background: rgba(59, 130, 246, 0.2); color: #60a5fa; padding: 4px 10px; border-radius: 12px; font-weight: 600; font-size: 12px; }
            .tag-selector { display: flex; gap: 8px; flex-wrap: wrap; }
            .tag-opt { padding: 8px 16px; border-radius: 20px; border: 1px solid #334155; background: #0f172a; color: #94a3b8; font-weight: 700; font-size: 13px; cursor: pointer; transition: all .15s ease; }
            .tag-opt:hover { border-color: #60a5fa; color: #fff; }
            .tag-opt.selected-new { background: #10b981; color: #fff; border-color: #10b981; box-shadow: 0 0 10px rgba(16,185,129,.4); }
            .tag-opt.selected-end { background: #f59e0b; color: #1e293b; border-color: #f59e0b; box-shadow: 0 0 10px rgba(245,158,11,.4); }
            .tag-opt.selected-off { background: #475569; color: #fff; border-color: #475569; }
            .table-tag { padding: 2px 8px; border-radius: 10px; font-size: 11px; font-weight: 800; margin-left: 6px; display: inline-block; }
            .table-tag.new { background: rgba(16,185,129,.2); color: #34d399; }
            .table-tag.end { background: rgba(245,158,11,.2); color: #fbbf24; }
            .delete-btn { background: rgba(239, 68, 68, 0.2); color: #f87171; border: 1px solid rgba(239, 68, 68, 0.3); padding: 6px 12px; border-radius: 8px; cursor: pointer; font-weight: 600; transition: 0.2s; } .delete-btn:hover { background: #ef4444; color: white; }
            .empty-state { text-align: center; padding: 40px; color: #64748b; }
            
            /* Edit Modal Styles */
            .modal { display: none; position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.7); z-index: 2000; align-items: center; justify-content: center; }
            .modal-content { background: #1e293b; padding: 25px; border-radius: 12px; width: 90%; max-width: 400px; color: #fff; }
            .modal-content h3 { margin-top: 0; color: #ef4444; }
            .form-group { margin-bottom: 15px; }
            .form-group label { display: block; margin-bottom: 5px; color: #94a3b8; font-size: 14px; }
            .form-group input { width: 100%; padding: 10px; border-radius: 6px; border: 1px solid #334155; background: #0f172a; color: #fff; box-sizing: border-box; }
            .modal-buttons { display: flex; gap: 10px; margin-top: 20px; }
            .btn-save { background: #22B8FF; color: white; border: none; padding: 10px 20px; border-radius: 6px; cursor: pointer; font-weight: bold; flex: 1; }
            .btn-cancel { background: #334155; color: white; border: none; padding: 10px 20px; border-radius: 6px; cursor: pointer; flex: 1; }
        </style>
    </head>
    <body>
        <div class="header"><h1><i class="fa-solid fa-shield-halved"></i> Admin Panel</h1><p>Movie Box Control Center</p></div>
        <div class="stats-grid">
            <div class="stat-card users"><h3>Total Users</h3><div class="value"><i class="fa-solid fa-users"></i> <span id="totalUsers">0</span></div></div>
            <div class="stat-card today-users"><h3>Today's New Users</h3><div class="value"><i class="fa-solid fa-user-plus"></i> <span id="todayUsers">0</span></div></div>
            <div class="stat-card clicks"><h3>Total Clicks</h3><div class="value"><i class="fa-solid fa-eye"></i> <span id="totalClicks">0</span></div></div>
            <div class="stat-card today-clicks"><h3>Today's Clicks</h3><div class="value"><i class="fa-solid fa-chart-line"></i> <span id="todayClicks">0</span></div></div>
            <div class="stat-card live-users"><h3>Live Active (1m)</h3><div class="value"><i class="fa-solid fa-signal"></i> <span id="activeUsers">0</span></div></div>
        </div>
        <div class="table-container"><div class="table-header">
    <h2><i class="fa-solid fa-film"></i> Uploaded Movies</h2>
    <input type="text" id="movieSearchInput" placeholder="🔍 Search movie..." style="padding: 8px 12px; border-radius: 8px; border: 1px solid #334155; background: #0f172a; color: #fff; outline: none; width: 150px;">
</div><table><thead><tr><th>Title</th><th>Quality</th><th>Category</th><th>Views</th><th>Action</th></tr></thead><tbody id="movieTableBody"><tr><td colspan="5" class="empty-state">Loading data...</td></tr></tbody></table></div>

        <!-- 🎬 সিরিজ পেজিনেশন সেটিংস কার্ড: প্রতি পেজে কতগুলো এপিসোড দেখাবে — অ্যাডমিনের নিজের কন্ট্রোল -->
        <div class="table-container" style="margin-top:16px;">
            <div class="table-header"><h2><i class="fa-solid fa-clapperboard"></i> Series Pagination</h2></div>
            <div style="padding: 14px 16px; display: flex; gap: 12px; align-items: center; flex-wrap: wrap;">
                <label style="color: #94a3b8; font-size: 14px; font-weight: 600;">📄 প্রতি পেজে এপিসোড:</label>
                <input type="number" id="seriesPerPageInput" min="1" max="50" value="10" style="padding: 8px 12px; border-radius: 8px; border: 1px solid #334155; background: #0f172a; color: #fff; outline: none; width: 90px;">
                <button class="btn-save" onclick="saveSeriesPerPage()">💾 Save</button>
                <span id="seriesPerPageStatus" style="color: #10b981; font-size: 13px; font-weight: 600;"></span>
                <small style="color: #64748b; width: 100%; font-size: 12px;">ইউজাররা সিরিজের এপিসোড এই সংখ্যায় পেজে ভাগ হয়ে দেখবে (পেজ ১, ২, ৩...)। বট কমান্ড <code>/setseriespage 10</code> দিয়েও বদলানো যায়।</small>
            </div>
        </div>

        <!-- Edit Modal HTML -->
        <div id="editModal" class="modal">
            <div class="modal-content">
                <h3>✏️ Edit Movie</h3>
                <input type="hidden" id="editId">
                
                <div class="form-group">
                    <label>Title</label>
                    <input type="text" id="editTitle">
                </div>
                
                <div class="form-group">
                    <label>Poster Photo ID (File ID)</label>
                    <input type="text" id="editPhoto" placeholder="Paste new Telegram File ID here">
                </div>

                <div class="form-group">
                    <label>Quality</label>
                    <input type="text" id="editQuality">
                </div>

                <div class="form-group">
                    <label>🏷️ Series Tag — NEW / END (পুরো সিরিজে প্রযোজ্য, সেভ করলেই সবার কাছে চলে যাবে)</label>
                    <div class="tag-selector" id="tagSelector">
                        <button type="button" class="tag-opt selected-off" data-tag="" onclick="pickTag('', this)">ট্যাগ নেই</button>
                        <button type="button" class="tag-opt" data-tag="NEW" onclick="pickTag('NEW', this)">NEW</button>
                        <button type="button" class="tag-opt" data-tag="END" onclick="pickTag('END', this)">END</button>
                    </div>
                </div>

                <div class="form-group">
                    <label>Year</label>
                    <input type="text" id="editYear">
                </div>

                <div class="form-group">
                    <label>Categories (Comma separated)</label>
                    <input type="text" id="editCategories" placeholder="e.g. Action, Thriller">
                </div>

                <div class="modal-buttons">
                    <button class="btn-save" onclick="saveMovieEdit()">💾 Save Changes</button>
                    <button class="btn-cancel" onclick="closeEditModal()">❌ Cancel</button>
                </div>
            </div>
        </div>

        <script>
            async function fetchStats() { try { const res = await fetch('/api/admin/stats'); const data = await res.json(); document.getElementById('totalUsers').innerText = data.total_users; document.getElementById('todayUsers').innerText = data.today_users; document.getElementById('totalClicks').innerText = data.total_clicks; document.getElementById('todayClicks').innerText = data.today_clicks; document.getElementById('activeUsers').innerText = data.active_users; } catch(e) {} }
            let allMovies = [];
            async function fetchMovies() { 
                try { 
                    const res = await fetch('/api/admin/movies'); 
                    allMovies = await res.json(); 
                    renderMovies(allMovies); 
                } catch(e) {} 
            }

            function renderMovies(moviesToRender) {
                const tbody = document.getElementById('movieTableBody'); 
                if(moviesToRender.length === 0) { 
                    tbody.innerHTML = '<tr><td colspan="5" class="empty-state">No movies found.</td></tr>'; 
                    return; 
                } 
                tbody.innerHTML = moviesToRender.map(m => `
                    <tr id="row-${m._id}">
                        <td><strong>${m.title}</strong>${m.tag === 'NEW' ? '<span class="table-tag new">NEW</span>' : (m.tag === 'END' ? '<span class="table-tag end">END</span>' : '')}<br><small>ID: ${m._id}</small></td>
                        <td>${m.quality || 'N/A'}</td>
                        <td>${(m.categories || []).join(', ')}</td>
                        <td><span class="view-badge"><i class="fa-solid fa-eye"></i> ${m.clicks || 0}</span></td>
                        <td>
                            <button class="delete-btn" onclick="deleteMovie('${m._id}')" style="margin-right:5px;"><i class="fa-solid fa-trash"></i> Delete</button>
                            <button class="btn-save" onclick="openEditModal('${m._id}')" style="padding: 6px 12px; font-size: 12px; background: #22B8FF; border:none; color:white; border-radius:4px; cursor:pointer;">✏️ Edit</button>
                        </td>
                    </tr>`).join(''); 
            }

            document.getElementById('movieSearchInput').addEventListener('input', function(e) {
                const searchTerm = e.target.value.toLowerCase();
                const filteredMovies = allMovies.filter(m => 
                    (m.title || '').toLowerCase().includes(searchTerm) || 
                    (m.quality || '').toLowerCase().includes(searchTerm) ||
                    (m.categories || []).join(' ').toLowerCase().includes(searchTerm)
                );
                renderMovies(filteredMovies);
            });
            
            async function deleteMovie(id) { if(!confirm("Delete this file?")) return; try { const res = await fetch(`/api/admin/movie/${id}`, { method: 'DELETE' }); const data = await res.json(); if(data.ok) { document.getElementById(`row-${id}`).remove(); fetchStats(); } } catch(e) {} }
            
            // Edit Modal Functions
            let currentEditTag = '';
            function pickTag(tag, btnEl) {
                // 🏷️ ট্যাগ সিলেক্টর: একটাতে ক্লিক করলে সেটাই সিলেক্টেড (Save চাপলে পুরো সিরিজে প্রয়োগ)
                currentEditTag = tag;
                document.querySelectorAll('#tagSelector .tag-opt').forEach(function(b) { b.classList.remove('selected-new', 'selected-end', 'selected-off'); });
                btnEl.classList.add(tag === 'NEW' ? 'selected-new' : (tag === 'END' ? 'selected-end' : 'selected-off'));
            }
            function applyTagSelection(tag) {
                const opts = document.querySelectorAll('#tagSelector .tag-opt');
                opts.forEach(function(b) {
                    b.classList.remove('selected-new', 'selected-end', 'selected-off');
                    if ((b.dataset.tag || '') === tag) b.classList.add(tag === 'NEW' ? 'selected-new' : (tag === 'END' ? 'selected-end' : 'selected-off'));
                });
            }
            function openEditModal(id) {
                const movie = allMovies.find(m => m._id === id);
                if (!movie) return;

                document.getElementById('editId').value = movie._id;
                document.getElementById('editTitle').value = movie.title || '';
                document.getElementById('editPhoto').value = movie.photo_id || '';
                document.getElementById('editQuality').value = movie.quality || '';
                document.getElementById('editYear').value = movie.year || '';
                document.getElementById('editCategories').value = (movie.categories || []).join(', ');
                currentEditTag = movie.tag || '';
                applyTagSelection(currentEditTag);

                document.getElementById('editModal').style.display = 'flex';
            }

            function closeEditModal() {
                document.getElementById('editModal').style.display = 'none';
            }

            async function saveMovieEdit() {
                const id = document.getElementById('editId').value;
                const data = {
                    title: document.getElementById('editTitle').value,
                    photo_id: document.getElementById('editPhoto').value,
                    quality: document.getElementById('editQuality').value,
                    year: document.getElementById('editYear').value,
                    categories: document.getElementById('editCategories').value.split(',').map(s => s.trim()).filter(s => s !== ''),
                    tag: currentEditTag
                };

                try {
                    const res = await fetch(`/api/admin/movie/${id}`, {
                        method: 'PUT',
                        headers: { 'Content-Type': 'application/json' },
                        body: JSON.stringify(data)
                    });
                    
                    const result = await res.json();
                    if (result.ok) {
                        alert('✅ Movie Updated Successfully!');
                        closeEditModal();
                        fetchMovies(); // টেবিল রিফ্রেশ করার জন্য
                    } else {
                        alert('❌ Error updating movie: ' + (result.detail || 'Unknown error'));
                    }
                } catch (error) {
                    console.error(error);
                    alert('❌ An error occurred');
                }
            }

            fetchStats(); fetchMovies(); setInterval(fetchStats, 60000);

            // 🎬 সিরিজ পেজিনেশন সেটিং: লোড + সেভ
            async function loadSeriesPerPage() { try { const res = await fetch('/api/admin/series-per-page'); const d = await res.json(); if(d.ok) document.getElementById('seriesPerPageInput').value = d.value || 10; } catch(e) {} }
            async function saveSeriesPerPage() {
                const v = parseInt(document.getElementById('seriesPerPageInput').value);
                if(!v || v < 1 || v > 50) { alert('⚠️ ১ থেকে ৫০ এর মধ্যে সংখ্যা দিন!'); return; }
                try {
                    const res = await fetch('/api/admin/series-per-page', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ value: v }) });
                    const d = await res.json();
                    if(d.ok) { const st = document.getElementById('seriesPerPageStatus'); st.innerText = '✅ সেভ হয়েছে — এখন ' + d.value + ' এপিসোড/পেজ'; setTimeout(() => { st.innerText = ''; }, 4000); }
                    else alert('❌ Save failed!');
                } catch(e) { alert('❌ Error saving'); }
            }
            loadSeriesPerPage();
        </script>
    </body></html>'''
    return HTMLResponse(html_code)

@app.get("/api/admin/stats")
async def admin_stats(auth: bool = Depends(verify_admin)):
    now = datetime.datetime.utcnow(); today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    total_users = await db.users.count_documents({}); today_users = await db.users.count_documents({"joined_at": {"$gte": today_start}})
    one_min_ago = now - datetime.timedelta(minutes=1); active_users = await db.users.count_documents({"last_active": {"$gte": one_min_ago}})
    total_clicks_res = await db.movies.aggregate([{"$group": {"_id": None, "total": {"$sum": "$clicks"}}}]).to_list(1); total_clicks = total_clicks_res[0]["total"] if total_clicks_res else 0
    today_clicks = await db.user_unlocks.count_documents({"unlocked_at": {"$gte": today_start}})
    return {"total_users": total_users, "today_users": today_users, "active_users": active_users, "total_clicks": total_clicks, "today_clicks": today_clicks}

@app.get("/api/movies/trending")
async def get_trending_movies():
    try:
        now = datetime.datetime.utcnow()
        # গত ৩০ দিনের মধ্যে যেগুলো বেশি দেখা হয়েছে (Top 10)
        thirty_days_ago = now - datetime.timedelta(days=30)
        movies = await db.movies.find({"created_at": {"$gte": thirty_days_ago}}).sort("clicks", -1).limit(10).to_list(10)
        
        for m in movies:
            m["_id"] = str(m["_id"])
        return movies
    except Exception as e:
        return []

@app.get("/api/movies/recent")
async def get_recent_movies():
    try:
        # সবশেষে আপলোড করা ১০টি মুভি (created_at অনুযায়ী সর্ট করা)
        movies = await db.movies.find({}).sort("created_at", -1).limit(10).to_list(10)
        for m in movies:
            m["_id"] = str(m["_id"])
        return movies
    except Exception as e:
        return []

@app.get("/api/admin/movies")
async def admin_movies(auth: bool = Depends(verify_admin)):
    movies = await db.movies.find({}).sort("created_at", -1).to_list(1000)
    for m in movies: m["_id"] = str(m["_id"])
    await attach_series_tags(movies)  # 🏷️ অ্যাডমিন প্যানেলের টেবিল/এডিট মোডালে ট্যাগ দেখানোর জন্য
    return movies

@app.delete("/api/admin/movie/{movie_id}")
async def delete_movie(movie_id: str, auth: bool = Depends(verify_admin)):
    result = await db.movies.delete_one({"_id": ObjectId(movie_id)})
    if result.deleted_count == 1: return {"ok": True}
    raise HTTPException(status_code=404, detail="Movie not found")

@app.post("/api/user/ping")
async def user_ping(request: Request):
    try:
        body = await request.json()
        user_id = body.get("user_id")
        if user_id:
            await db.users.update_one({"user_id": user_id}, {"$set": {"last_active": datetime.datetime.utcnow()}})
        return {"ok": True}
    except:
        return {"ok": False}

@app.put("/api/admin/movie/{movie_id}")
async def update_movie(movie_id: str, movie_data: dict = Body(...), auth: bool = Depends(verify_admin)):
    # 🏷️ ট্যাগ আলাদা হ্যান্ডেল: পুরো সিরিজের (একই টাইটেল) উপর প্রযোজ্য — series_tags কালেকশনে সেভ,
    # মুভি ডকে লেখা হয় না। সেভ করলেই সব ইউজারের কাছে সাথে সাথে দেখা যায় (লিস্ট API-তে এমবেড)।
    had_tag = "tag" in movie_data
    if had_tag:
        doc = await db.movies.find_one({"_id": ObjectId(movie_id)})
        title_for_tag = (movie_data.get("title") or "").strip() or (doc.get("title", "") if doc else "")
        if title_for_tag:
            tag = (str(movie_data["tag"]) or "").strip().upper()
            if tag in ("NEW", "END"): await db.series_tags.update_one({"title": title_for_tag}, {"$set": {"tag": tag}}, upsert=True)
            else: await db.series_tags.delete_one({"title": title_for_tag})
        movie_data = {k: v for k, v in movie_data.items() if k != "tag"}

    # খালি ভ্যালু ফিল্টার করা
    update_data = {k: v for k, v in movie_data.items() if v is not None and v != ""}

    # ডাটাবেস আপডেট
    result = await db.movies.update_one({"_id": ObjectId(movie_id)}, {"$set": update_data}) if update_data else None

    if (result and result.modified_count > 0) or had_tag:
        return {"ok": True, "message": "Movie updated successfully"}
    raise HTTPException(status_code=400, detail="Failed to update movie")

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
# 9. Main Web App UI
# ==========================================
@app.get("/", response_class=HTMLResponse)
async def web_ui():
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
            .ws-bn { font-size: 18px; color: #94a3b8; margin-top: 10px; opacity: 0; animation: fadeUp 1s 0.5s forwards; }
            @keyframes pulse { 0% { transform: scale(1); } 50% { transform: scale(1.05); } 100% { transform: scale(1); } }
            @keyframes fadeUp { to { opacity: 1; transform: translateY(-10px); } }
            header { display: flex; justify-content: center; align-items: center; padding: 15px; border-bottom: 1px solid #1e293b; position: sticky; top: 0; background: rgba(15, 23, 42, 0.95); backdrop-filter: blur(10px); z-index: 1000; cursor: pointer; }
            body.oled-mode header { background: rgba(0, 0, 0, 0.95); border-color: #1a1a1a; }
            .logo { display: flex; align-items: center; font-size: 24px; font-weight: 900; background: linear-gradient(45deg, #ff416c, #ff4b2b); -webkit-background-clip: text; -webkit-text-fill-color: transparent; }
            .page-section { display: none; padding-bottom: 80px; }
            .page-section.active { display: block; }
            .cat-row { display: flex; flex-wrap: wrap; gap: 8px; padding: 15px; }
            .cat-chip { background: #1e293b; padding: 8px 16px; border-radius: 20px; white-space: nowrap; cursor: pointer; border: 1px solid #ef4444; font-weight: 600; font-size: 12px; transition: 0.3s; color: #cbd5e1; }
            .cat-chip.active { background: linear-gradient(45deg, #ef4444, #dc2626); border-color: #ef4444; color: white; box-shadow: 0 0 12px rgba(239, 68, 68, 0.4); }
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
            .movie-title { font-size: 14px; font-weight: 700; color: #fff; margin-bottom: 5px; text-shadow: 0 2px 4px rgba(0,0,0,0.8); white-space: normal; line-height: 1.4; display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
            .movie-cats { display: flex; flex-wrap: wrap; gap: 5px; }
            .movie-cat-tag { background: rgba(239, 68, 68, 0.8); padding: 3px 8px; border-radius: 6px; font-size: 10px; font-weight: 600; color: #fff; }
            .fav-btn { position: absolute; top: 10px; right: 10px; background: rgba(0,0,0,0.6); border: none; width: 30px; height: 30px; border-radius: 50%; color: white; font-size: 14px; cursor: pointer; display: flex; align-items: center; justify-content: center; z-index: 10; }
            .fav-btn.active { color: #ef4444; }
            .admin-view-badge {
                position: absolute;
                top: 10px;
                left: 10px;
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
            .adult-lock-overlay { position: absolute; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.7); display: flex; align-items: center; justify-content: center; color: #ef4444; font-size: 40px; z-index: 5; }
            .floating-btn { position: fixed; right: 15px; width: 50px; height: 50px; border-radius: 50%; display: flex; align-items: center; justify-content: center; font-size: 20px; z-index: 500; cursor: pointer; box-shadow: 0 4px 15px rgba(0,0,0,0.5); border: 2px solid white; text-decoration: none; color: white; }
            .btn-tg { bottom: 160px; background: linear-gradient(45deg, #24A1DE, #1b7ba8); }
            .btn-18 { bottom: 100px; background: linear-gradient(45deg, #ef4444, #b91c1c); font-weight: bold; }
            .bottom-nav { position: fixed; bottom: 0; left: 0; width: 100%; background: rgba(15, 23, 42, 0.95); backdrop-filter: blur(10px); border-top: 1px solid #1e293b; display: flex; justify-content: space-around; padding: 10px 0; z-index: 1000; }
            body.oled-mode .bottom-nav { background: rgba(0, 0, 0, 0.95); border-color: #1a1a1a; }
            .nav-item { display: flex; flex-direction: column; align-items: center; color: #64748b; font-size: 11px; font-weight: 600; cursor: pointer; border: none; background: none; }
            .nav-item i { font-size: 20px; margin-bottom: 3px; }
            .nav-item.active { color: #ef4444; }
            .modal { position: fixed; top: 0; left: 0; width: 100%; height: 100%; background: rgba(0,0,0,0.85); display: none; align-items: flex-end; justify-content: center; z-index: 3000; }
            .modal-content { background: #1e293b; width: 100%; max-width: 400px; padding: 25px; border-radius: 20px 20px 0 0; max-height: 90vh; overflow-y: auto; position: relative; }
            body.oled-mode .modal-content { background: #000000; }
            .detail-img { width: 100%; height: 250px; object-fit: cover; border-radius: 12px; margin-bottom: 15px; }
            .detail-title { font-size: 22px; font-weight: 800; margin-bottom: 5px; }
            .detail-meta { color: #94a3b8; font-size: 14px; margin-bottom: 15px; }
            .close-icon { position: absolute; top: 12px; right: 15px; width: 32px; height: 32px; border-radius: 50%; background: rgba(0,0,0,0.6); color: #fff; font-size: 18px; display: flex; align-items: center; justify-content: center; cursor: pointer; border: none; }
            .dl-file-btn { display: flex; align-items: center; justify-content: space-between; width: 100%; padding: 15px; background: #0f172a; border: 1px solid #334155; color: white; font-weight: 700; border-radius: 10px; margin-bottom: 10px; cursor: pointer; }
            body.oled-mode .dl-file-btn { background: #050505; border-color: #1a1a1a; }
            .dl-file-btn i { color: #ef4444; font-size: 18px; }
            .dl-file-btn.unlocked i { color: #10b981; }
            /* 🎬 সিরিজ এপিসোড পেজিনেশন — নিজেদের ডিজাইন: গ্রেডিয়েন্ট অ্যাক্টিভ চিপ + গোল তীর বাটন + পেজ ইন্ডিকেটর */
            .ep-pagination { display: flex; align-items: center; gap: 8px; margin-bottom: 8px; }
            .ep-chip-row { display: flex; gap: 8px; overflow-x: auto; flex: 1; padding: 3px; scroll-behavior: smooth; scrollbar-width: none; }
            .ep-chip-row::-webkit-scrollbar { display: none; }
            .ep-page-chip { flex-shrink: 0; padding: 9px 15px; border-radius: 999px; border: 1px solid #334155; background: #0f172a; color: #94a3b8; font-weight: 700; font-size: 12.5px; cursor: pointer; transition: all .18s ease; white-space: nowrap; }
            .ep-page-chip:hover { border-color: #ef4444; color: #fff; transform: translateY(-1px); }
            .ep-page-chip.active { background: linear-gradient(135deg, #ef4444, #f97316); color: #fff; border-color: transparent; box-shadow: 0 4px 14px rgba(239, 68, 68, .35); }
            .ep-nav-btn { flex-shrink: 0; width: 36px; height: 36px; border-radius: 50%; border: 1px solid #334155; background: #0f172a; color: #e2e8f0; cursor: pointer; font-size: 13px; transition: all .18s ease; display: flex; align-items: center; justify-content: center; }
            .ep-nav-btn:hover:not(:disabled) { border-color: #ef4444; color: #ef4444; transform: translateY(-1px); }
            .ep-nav-btn:disabled { opacity: .35; cursor: not-allowed; }
            .ep-page-indicator { text-align: center; color: #64748b; font-size: 12px; font-weight: 600; margin: 0 0 12px; }
            body.oled-mode .ep-page-chip, body.oled-mode .ep-nav-btn { background: #050505; border-color: #1a1a1a; }
            /* ⇅ নতুন আগে / পুরাতন আগে টগল — সবাই (ইউজার) সুইচ করতে পারবে, রেফারেন্সের মতোই */
            .ep-order-btn { flex-shrink: 0; padding: 8px 12px; border-radius: 999px; border: 1px solid #334155; background: #0f172a; color: #38bdf8; font-weight: 700; font-size: 11.5px; cursor: pointer; transition: all .18s ease; white-space: nowrap; display: flex; align-items: center; gap: 6px; }
            .ep-order-btn:hover { border-color: #38bdf8; color: #7dd3fc; transform: translateY(-1px); }
            body.oled-mode .ep-order-btn { background: #050505; border-color: #1a1a1a; }
            /* 🔥 রিয়েল অ্যানিমেটেড ডাউনলোড বাটন — শিমার সুইপ + লক পালস + স্ট্যাগার এন্ট্রি (কোনো ইমোজি নেই) */
            .dl-file-btn { position: relative; overflow: hidden; transition: transform .18s ease, border-color .18s ease, box-shadow .18s ease; animation: dlIn .38s cubic-bezier(.2,.8,.3,1) both; animation-delay: calc(var(--i, 0) * 45ms); }
            .dl-file-btn::after { content: ''; position: absolute; top: 0; left: -130%; width: 55%; height: 100%; background: linear-gradient(105deg, transparent, rgba(255,255,255,.09), transparent); transform: skewX(-18deg); animation: dlShimmer 3.4s ease-in-out infinite; pointer-events: none; }
            .dl-file-btn.unlocked::after { background: linear-gradient(105deg, transparent, rgba(16,185,129,.16), transparent); animation-duration: 2.4s; }
            .dl-file-btn:hover { transform: translateY(-2px); border-color: #ef4444; box-shadow: 0 8px 22px rgba(239,68,68,.18); }
            .dl-file-btn.unlocked:hover { border-color: #10b981; box-shadow: 0 8px 22px rgba(16,185,129,.2); }
            .dl-file-btn:active { transform: scale(.97); }
            .dl-file-btn i { animation: lockPulse 2.6s ease-in-out infinite; }
            .dl-file-btn.unlocked i { animation: unlockGlow 2.6s ease-in-out infinite; }
            @keyframes dlShimmer { 0% { left: -130%; } 55% { left: 140%; } 100% { left: 140%; } }
            @keyframes lockPulse { 0%, 100% { transform: scale(1); } 50% { transform: scale(1.16); } }
            @keyframes unlockGlow { 0%, 100% { text-shadow: 0 0 3px rgba(16,185,129,.25); } 50% { text-shadow: 0 0 12px rgba(16,185,129,.85); } }
            @keyframes dlIn { from { opacity: 0; transform: translateY(14px) scale(.98); } to { opacity: 1; transform: none; } }
            .ep-page-chip.active { animation: chipGlow 2.8s ease-in-out infinite; }
            @keyframes chipGlow { 0%, 100% { box-shadow: 0 4px 14px rgba(239,68,68,.35); } 50% { box-shadow: 0 4px 20px rgba(239,68,68,.6); } }
            /* 🏷️ NEW/END ট্যাগ ব্যাজ — পোস্টার কার্ড, ডিটেইল হেডার ও এপিসোড বাটনে (রেফারেন্সের END ব্যাজের মতো) */
            .tag-badge { position: absolute; bottom: 8px; left: 8px; padding: 3px 10px; border-radius: 999px; font-size: 10.5px; font-weight: 800; letter-spacing: .6px; z-index: 3; box-shadow: 0 3px 10px rgba(0,0,0,.4); }
            .tag-badge.tag-new { background: linear-gradient(135deg, #10b981, #059669); color: #fff; }
            .tag-badge.tag-end { background: linear-gradient(135deg, #f59e0b, #d97706); color: #1e293b; }
            .detail-tag-pill { display: inline-block; padding: 4px 12px; border-radius: 999px; font-size: 11px; font-weight: 800; letter-spacing: .6px; margin-right: 8px; vertical-align: middle; }
            .detail-tag-pill.tag-new { background: linear-gradient(135deg, #10b981, #059669); color: #fff; }
            .detail-tag-pill.tag-end { background: linear-gradient(135deg, #f59e0b, #d97706); color: #1e293b; }
            .ep-tag-badge { position: absolute; top: 8px; right: 12px; padding: 2.5px 9px; border-radius: 999px; font-size: 10px; font-weight: 800; letter-spacing: .6px; box-shadow: 0 3px 8px rgba(0,0,0,.45); animation: badgePop .35s cubic-bezier(.2,.9,.3,1.4) both; }
            .ep-tag-badge.tag-new { background: linear-gradient(135deg, #10b981, #059669); color: #fff; }
            .ep-tag-badge.tag-end { background: linear-gradient(135deg, #f59e0b, #d97706); color: #1e293b; }
            @keyframes badgePop { from { opacity: 0; transform: scale(.5); } to { opacity: 1; transform: scale(1); } }
            @media (prefers-reduced-motion: reduce) { .dl-file-btn, .dl-file-btn i, .dl-file-btn::after, .ep-page-chip.active, .ep-tag-badge { animation: none !important; } }
            .age-box { text-align: center; }
            .age-btn { width: 100%; padding: 15px; border-radius: 12px; font-weight: 700; border: none; font-size: 16px; cursor: pointer; margin-top: 15px; }
            .age-yes { background: #ef4444; color: white; }
            .age-no { background: #334155; color: white; }
            .ad-box { text-align: center; padding: 20px; }
            .ad-icon { font-size: 60px; margin-bottom: 10px; color: #fbbf24; }
            .ad-title { color: #fbbf24; font-size: 20px; font-weight: 800; margin-bottom: 15px; }
            .ad-box-orange { background: #ea580c; color: white; padding: 12px; border-radius: 8px; margin-bottom: 10px; font-weight: 600; }
            .ad-box-black { background: #000000; color: #e2e8f0; padding: 12px; border-radius: 8px; margin-bottom: 20px; font-size: 14px; }
            .ad-action-btn { width: 100%; padding: 15px; border-radius: 8px; font-weight: 700; border: none; font-size: 16px; cursor: pointer; margin-bottom: 10px; }
            .btn-ad-open { background: #ea580c; color: white; }
            .btn-ad-unlock { background: #10b981; color: white; }
            .btn-ad-tryagain { background: #ef4444; color: white; }
            .search-box { padding: 0 15px 15px; }
            .search-input { width: 100%; padding: 14px; border-radius: 12px; border: none; outline: none; background: #1e293b; color: #fff; font-size: 15px; border: 1px solid #334155; }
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
         .cat-small-tag {
         background: rgba(255, 255, 255, 0.1);
         color: #cbd5e1;
         padding: 2px 6px;
         border-radius: 4px;
         font-size: 10px;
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
            font-size: 18px; 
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

        </style>
    </head>
    <body>
        <div id="welcomeScreen"><div class="ws-brand">Movie Box</div><div class="ws-bn">মুভি বক্স জগতে স্বাগতম</div></div>
        <header onclick="switchTab('home')"><div class="logo">Movie Box</div></header>

        <div id="tabHome" class="page-section active">
            <div class="search-box"><input type="text" id="searchInput" class="search-input" placeholder="🔍 খুঁজুন..."></div>
            <div class="cat-row">
                <div class="cat-chip active" onclick="filterCat('Home', this)">HOME</div>
                <div class="cat-chip" onclick="filterCat('Bangla', this)">BANGLA</div>
                <div class="cat-chip" onclick="filterCat('Bangla Dubbed', this)">BANGLA DUBBED</div>
                <div class="cat-chip" onclick="filterCat('Hindi Dubbed', this)">HINDI DUBBED</div>
                <div class="cat-chip" onclick="filterCat('Hollywood', this)">HOLLYWOOD</div>
                <div class="cat-chip" onclick="filterCat('Web Series', this)">WEB SERIES</div>
                <div class="cat-chip" onclick="filterCat('K-Drama', this)">K-DRAMA</div>
                <div class="cat-chip" onclick="filterCat('Anime', this)">ANIME</div>
                <div class="cat-chip" onclick="filterCat('Horror', this)">HORROR</div>
                <div class="cat-chip" onclick="verify18(this)">ADULT CONTENT</div>
            </div>
            
            <!-- ✅ TRENDING NOW SLIDER -->
            <div class="trending-section-wrapper">
                <div class="section-header"><i class="fa-solid fa-fire"></i> Trending Now</div>
                <div class="trending-slider-container" id="trendingSlider">
                    <div style="width: 100%; text-align: center; color: #64748b; padding: 20px;">Loading...</div>
                </div>
            </div>

            <!-- 💰 300x250 ব্যানার অ্যাড (Home) -->
            <div style="display:flex; justify-content:center; margin: 5px 15px 15px 15px;">
                __BANNER_AD__
            </div>

            <!-- ✅ RECENTLY ADDED HEADER -->
            <div style="padding: 0 15px 10px 15px;">
                <div class="section-header" style="margin-bottom: 5px; margin-left: 0px;">
                    <i class="fa-solid fa-clock"></i> Recently Added
                </div>
            </div>

            <div class="movie-list" id="movieListHome"><div class="skeleton"></div><div class="skeleton"></div></div>
            <div id="paginationHome" class="pagination-container"></div>
        </div>

        <div id="tabSearch" class="page-section"><div class="search-box" style="padding-top:15px;"><input type="text" id="searchInputMain" class="search-input" placeholder="🔍 সার্চ..." oninput="searchMovies()"></div><div class="movie-list" id="movieListSearch"></div><div id="paginationSearch" class="pagination-container"></div></div>
        <div id="tabFav" class="page-section"><h3 style="padding: 15px; color: #fbbf24;">❤️ ফেভারিট</h3><div class="movie-list" id="movieListFav"></div></div>
        
        <div id="tabSurprise" class="page-section">
            <div style="display: flex; flex-direction: column; align-items: center; justify-content: center; min-height: 60vh; text-align: center; padding: 20px;">
                <div style="font-size: 80px; margin-bottom: 20px; animation: pulse 1.5s infinite;">🎲</div>
                <h2 style="margin-bottom: 15px; color: #fbbf24;">মুভি রুলেট!</h2>
                <p style="color: #94a3b8; margin-bottom: 30px;">কী দেখবেন ঠিক করতে পারছেন না? বট আপনার জন্য একটি মুভি বেছে নিচ্ছে!</p>
                <button onclick="loadSurprise()" style="padding: 15px 40px; background: linear-gradient(45deg, #ff416c, #ff4b2b); color: white; border: none; border-radius: 30px; font-size: 18px; font-weight: 800; cursor: pointer; box-shadow: 0 0 20px rgba(255, 65, 108, 0.5);">🎲 Surprise Me!</button>
            </div>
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

        <a href="https://t.me/addlist/MwbWNafSFK4yZjhl" class="floating-btn btn-tg"><i class="fa-brands fa-telegram"></i></a>
        <a href="https://t.me/+W5V9-mn08jMyYTE1" class="floating-btn btn-18">18+</a>

        <div class="bottom-nav">
            <button class="nav-item active" onclick="switchTab('home', this)"><i class="fa-solid fa-house"></i>Home</button>
            <button class="nav-item" onclick="switchTab('search', this)"><i class="fa-solid fa-magnifying-glass"></i>Search</button>
            <button class="nav-item" onclick="switchTab('fav', this)"><i class="fa-solid fa-heart"></i>Favorites</button>
            <button class="nav-item" onclick="switchTab('surprise', this)"><i class="fa-solid fa-dice"></i>Surprise</button>
            <button class="nav-item" onclick="switchTab('profile', this)"><i class="fa-solid fa-user"></i>Profile</button>
        </div>

        <div id="ageModal" class="modal"><div class="modal-content age-box"><h2 style="color:#ef4444;">⚠️ বয়স সীমাবদ্ধতা</h2><p style="color:#cbd5e1; margin:15px 0;">আপনার বয়স কি ১৮ বছরের বেশি?</p><button class="age-btn age-yes" onclick="access18()">হ্যাঁ, আমি ১৮+</button><button class="age-btn age-no" onclick="closeModal('ageModal')">না</button></div></div>

        <div id="detailModal" class="modal">
            <div class="modal-content">
                <button class="close-icon" onclick="closeModal('detailModal')"><i class="fa-solid fa-xmark"></i></button>
                <img id="detailImg" class="detail-img" src="">
                <h2 id="detailTitle" class="detail-title"></h2>
                <div id="detailMeta" class="detail-meta"></div>
                <div id="detailCats" style="margin-bottom: 15px;"></div>
                <!-- 💰 ব্যানার অ্যাড এখন ডাউনলোড বাটনের উপরে (মোবাইল ইউজাররাও স্ক্রল না করেই দেখতে পাবে):
                     সাধারণ মুভিতে 320x50, ১৮+ মুভিতে 300x250 অ্যাডাল্ট ব্যানার -->
                <div id="detailBannerNormal" style="display:none; text-align:center; margin: 0 auto 12px auto;">
                    __BANNER_320__
                </div>
                <div id="detailBannerAdult" style="display:none; text-align:center; margin: 0 auto 12px auto;">
                    __BANNER_ADULT__
                </div>
                <div id="fileButtonsContainer"></div>
                <!-- 🔥 স্পন্সর অ্যাড (ডাউনলোড বাটনের নিচে, ডাউনলোড বাটনের মত সাইজ) -->
                <div id="detailSponsor" style="margin-top:4px;"></div>
            </div>
        </div>

        <!-- 🎯 "ফাইলটি প্রস্তুত" মেসেজ — Watch Now (ব্রডকাস্ট/লগ পোস্ট) চাপলে নতুন-পুরাতন সব ইউজারই এটা দেখবে.
             প্রথম Watch Now ক্লিকে অ্যাক্টিভ স্পন্সর লিংক খোলে (ইনকাম), ফিরে এসে আবার চাপলে ফাইলের পেজে যায়. ক্লোজ বাটন দিয়ে বের হওয়া যায়. -->
        <div id="fileGateModal" class="modal">
            <div class="modal-content" style="text-align: center;">
                <button class="close-icon" onclick="closeModal('fileGateModal')"><i class="fa-solid fa-xmark"></i></button>
                <div class="ad-icon">🎉</div>
                <h2 class="ad-title">ফাইলটি প্রস্তুত!</h2>
                <div class="ad-box-black">✨ সুখবর! আপনি এই ফাইলটি পাচ্ছেন: <b id="gateMovieTitle"></b><br><br>নিচের <b>Watch Now</b> বাটনে ক্লিক করে ফাইলটি দেখুন।</div>
                <button class="ad-action-btn btn-ad-open" id="gateWatchBtn" onclick="gateNextStep()">🎬 Watch Now</button>
                <button class="ad-action-btn" style="background:#334155; color:#fff;" onclick="closeModal('fileGateModal')">❌ বন্ধ করুন</button>
                <p style="color:#64748b; font-size:12px; margin-top:8px;">✨ প্রতিদিন নতুন মুভি আপডেট পেতে চ্যানেলে জয়েন করুন।</p>
            </div>
        </div>

        <div id="adModal" class="modal">
            <div class="modal-content ad-box">
                <div class="ad-icon">⚠️</div>
                <h2 class="ad-title">সতর্কতা!</h2>
                <div class="ad-box-orange">ডাউনলোড করতে হলে অবশ্যই বিজ্ঞাপন দেখুন!</div>
                <div class="ad-box-black"><span id="adStepText">লিংকে ক্লিক করে বিজ্ঞাপনটি দেখুন এবং কমপক্ষে <b>১০ সেকেন্ড</b> পর ফিরে এসে নিচের বাটনে ক্লিক করুন।</span></div>
                <button class="ad-action-btn btn-ad-open" id="adClickBtn" onclick="openAdLink()">বিজ্ঞাপন খুলুন</button>
                <button class="ad-action-btn btn-ad-unlock" id="adVerifyBtn" onclick="checkAdWatched()" style="display:none;">✅ অ্যাড দেখে ফিরে এসেছি</button>
                <button class="ad-action-btn btn-ad-tryagain" id="adTryAgainBtn" onclick="resetAdModal()" style="display:none;">TRY AGAIN</button>
                <p style="color:#64748b; font-size:12px; margin-top:5px;">💎 VIP হলে কোনো অ্যাড দেখতে হবে না — Profile ট্যাব থেকে VIP নিন!</p>
                <div style="display:flex; justify-content:center; margin-top:5px;">
                    __BANNER_AD__
                </div>
            </div>
        </div>

        <div id="successModal" class="modal">
            <div class="modal-content" style="text-align: center; padding-top: 40px;">
                <i class="fa-solid fa-circle-check" style="font-size:70px; color:#4ade80; margin-bottom:20px;"></i>
                <h2>ফাইল পাঠানো হয়েছে!</h2>
                <p style="color:#94a3b8; margin-top:10px;">বট চেক করুন। নতুন মুভি আপডেট পেতে চ্যানেলে জয়েন করুন!</p>
                <a href="https://t.me/addlist/MwbWNafSFK4yZjhl" target="_blank" class="join-channel-btn">🚀 Join Channel</a>
                <button class="dl-file-btn unlocked" onclick="closeModal('successModal'); tg.close();"><i class="fa-solid fa-check"></i> বটে যান</button>
            </div>
        </div>

        <!-- 🎯 নতুন ইউজার মোডাল: বটকে এখনো START করেননি, তাই ফাইল পাঠানো যায়নি —
             "বটে যান" চেপে START করলেই অ্যাড দেখা ফাইলটি অটোমেটিক ডেলিভারি হয়ে যাবে -->
        <div id="newUserModal" class="modal">
            <div class="modal-content" style="text-align: center; padding-top: 40px;">
                <i class="fa-solid fa-circle-check" style="font-size:70px; color:#4ade80; margin-bottom:20px;"></i>
                <h2>🎉 সাকসেসফুল!</h2>
                <p style="color:#94a3b8; margin-top:10px;">আপনার ফাইল প্রস্তুত! নিচের <b>বটে যান</b> বাটনে ক্লিক করে বট চ্যাট খুলুন, তারপর <b>START</b> চাপুন — ফাইলটি সাথে সাথেই আপনাকে পাঠিয়ে দেওয়া হবে।</p>
                <a id="newUserBotLink" href="#" target="_blank" class="join-channel-btn" style="background: linear-gradient(45deg, #ff416c, #ff4b2b);">🤖 বটে যান</a>
                <p style="color:#64748b; font-size:12px; margin-top:8px;">⚠️ অবশ্যই START চাপবেন — START চাপলেই ফাইল অটো চলে আসবে!</p>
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
                    }, 30000);
                }
            } catch(e) {}

            let tg = window.Telegram.WebApp; tg.expand();
            const DIRECT_LINKS = __DL_JSON__; const ADULT_DIRECT_LINKS = __ADL_JSON__; const INIT_DATA = tg.initData || ""; 
            const TOKEN = "__BOT_TOKEN__";
            const BOT_USERNAME = "__BOT_USERNAME__";
            let uid = tg.initDataUnsafe && tg.initDataUnsafe.user ? tg.initDataUnsafe.user.id : 0; 
            let isUserVip = false; 
            let isAdmin = false; // Admin Variable
            let activeCat = "Home"; let userFavs = []; let active18Btn = null; let activeFileId = null; let activeIsAdult = false; let adStartTime = 0; let currentViewMovies = [];
            let adRound = 0; let adCountdownTimer = null; let adSettings = {ad_count: 1, ad_wait: 10, series_per_page: 10, active_link: '', active_adult_link: ''}; let adAwayMs = 0; let adAwayStart = null; let adWasHidden = false;
            let homeCurrentPage = 1;
            let searchCurrentPage = 1;
            let trendingMovies = []; 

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
            
            function switchTab(tabName, btnEl) { document.querySelectorAll('.page-section').forEach(function(el) { el.classList.remove('active'); }); document.querySelectorAll('.nav-item').forEach(function(el) { el.classList.remove('active'); }); if(tabName === 'home') { activeCat = 'Home'; homeCurrentPage = 1; document.querySelectorAll('.cat-chip').forEach(function(el) { el.classList.remove('active'); }); var fc = document.querySelector('.cat-chip'); if(fc) fc.classList.add('active'); } document.getElementById('tab' + tabName.charAt(0).toUpperCase() + tabName.slice(1)).classList.add('active'); if(btnEl) btnEl.classList.add('active'); if(tabName === 'home') loadHomeMovies(1); if(tabName === 'fav') loadFavorites(); window.scrollTo({top:0, behavior:'smooth'}); }
            function filterCat(cat, btnEl) { activeCat = cat; homeCurrentPage = 1; document.querySelectorAll('.cat-chip').forEach(function(el) { el.classList.remove('active'); }); btnEl.classList.add('active'); loadHomeMovies(1); }
            
            function verify18(btnEl) { active18Btn = btnEl; if(localStorage.getItem('isAdult')) { if(btnEl) filterCat('Adult Content', btnEl); } else { document.getElementById('ageModal').style.display = 'flex'; } }
            function access18() { localStorage.setItem('isAdult', 'true'); closeModal('ageModal'); if(active18Btn) { filterCat('Adult Content', active18Btn); } else { loadHomeMovies(1); } }
            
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
                            ? '<div class="badge-18-slider">18+</div>' 
                            : '';
                        
                        const imgUrl = `/api/image/${m.photo_id}`;
                        const rank = index + 1;

                        return `
                        <div class="trending-card" onclick="openTrendingDetail(${index})">
                            <div class="poster-slider">
                                <img src="${imgUrl}" loading="lazy" alt="${m.title}">
                                ${badgeHtml}
                                <div class="rank-badge">${rank}</div>
                            </div>
                            <div class="info-slider">
                                <div class="movie-title-slider">${m.title}</div>
                                <div class="movie-meta-slider">
                                    <span>${m.quality || 'HD'}</span>
                                    <span>${m.year || 'N/A'}</span>
                                </div>
                            </div>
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
                    const cardWidth = 260; // 240px card + 20px gap
                    const maxScroll = slider.scrollWidth - slider.clientWidth;
                    
                    if (slider.scrollLeft >= maxScroll) {
                        slider.scrollTo({ left: 0, behavior: 'smooth' });
                    } else {
                        slider.scrollBy({ left: cardWidth, behavior: 'smooth' });
                    }
                }, 3000); 
            }

            function openTrendingDetail(index) {
                const originalView = currentViewMovies;
                currentViewMovies = trendingMovies;
                openDetail(index);
                currentViewMovies = originalView;
            }

            // ✅ Pagination Functions
            async function loadHomeMovies(page = 1) { 
                homeCurrentPage = page;
                const list = document.getElementById('movieListHome'); 
                list.innerHTML = '<div class="skeleton"></div>'; 
                try { 
                    const res = await fetch('/api/list?cat='+activeCat+'&uid='+uid+'&page='+page); 
                    const data = await res.json(); 
                    currentViewMovies = data.movies || []; 
                    // 🔥 প্রতি ৬টা মুভি কার্ডের পর পর স্পন্সর অ্যাড কার্ড ঢুকবে
                    // latestCtx: হোম ফিড (নতুন লিস্ট) থেকে খুললে সিরিজ সর্বশেষ এপিসোড থেকে শুরু হবে (শর্টকাট)
                    list.innerHTML = currentViewMovies.length > 0 ? currentViewMovies.map(function(m, index) { 
                        let card = createMovieCard(m, index, activeCat === 'Home' ? 1 : 0); 
                        if ((index + 1) % 6 === 0 && index < currentViewMovies.length - 1) card += sponsorCardHTML(false); 
                        return card; 
                    }).join('') : '<p style="text-align:center; color:#64748b; padding:30px;">কোনো মুভি পাওয়া যায়নি!</p>'; 
                    renderPagination(data.total_pages, homeCurrentPage, 'paginationHome', 'loadHomeMovies'); 
                } catch(e) {} 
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
                    list.innerHTML = currentViewMovies.length > 0 ? currentViewMovies.map(function(m, index) { return createMovieCard(m, index); }).join('') : '<p style="text-align:center; color:#64748b;">খুঁজে পাওয়া যায়নি!</p>'; 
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

            function createMovieCard(m, index, latestCtx) { 
                let isFav = userFavs.includes(m._id); 
                let isAdult = m.categories && m.categories.includes("Adult Content");
                let isVerified = localStorage.getItem('isAdult') === 'true';
                let catsHtml = (m.categories || []).map(function(c) { return `<span class="movie-cat-tag">${c}</span>`; }).join(''); 
                let imgSrc = (isAdult && !isVerified) ? 'https://via.placeholder.com/300x169/1e293b/ef4444?text=18%2B+🔒' : `/api/image/${m.photo_id}`;
                let lockOverlay = (isAdult && !isVerified) ? `<div class="adult-lock-overlay"><i class="fa-solid fa-lock"></i></div>` : '';
                let clickAction = (isAdult && !isVerified) ? `onclick="verify18(null)"` : `onclick="openDetail(${index}, ${latestCtx ? 1 : 0})"`;
                // 🏷️ NEW/END ট্যাগ ব্যাজ — পোস্টারের বাম-নিচে ইউজার দেখবে (অ্যাডমিন সেভ করলেই সবার কাছে চলে যায়)
                let tagBadge = (m.tag === 'NEW') ? '<div class="tag-badge tag-new">NEW</div>' : ((m.tag === 'END') ? '<div class="tag-badge tag-end">END</div>' : '');

                // Admin View Count Badge
                let adminViewBadge = '';
                if(isAdmin) {
                    adminViewBadge = `<div class="admin-view-badge"><i class="fa-solid fa-eye"></i> ${m.clicks || 0}</div>`;
                }
                
    return `<div class="movie-card" ${clickAction}>
                <div style="position: relative; flex-shrink: 0;">
                    <img src="${imgSrc}" style="width: 100%; aspect-ratio: 16/9; object-fit: cover;">
                    ${lockOverlay}
                    ${adminViewBadge}
                    ${tagBadge}
                </div>
                <div class="movie-info">
                    <div class="movie-title">${m.title}</div>
                    <div class="movie-meta-row">
                        <div class="left-meta">
                            <span class="year-badge">${m.year || 'N/A'}</span>
                        </div>
                        <div class="right-meta">
                            ${(m.categories || []).map(function(c) { return `<span class="cat-small-tag">${c}</span>`; }).join('')}
                        </div>
                    </div>
                </div>
                <button class="fav-btn ${isFav ? 'active' : ''}" onclick="event.stopPropagation(); toggleFav('${m._id}', this)"><i class="fa-solid fa-heart"></i></button>
            </div>`; 
            }

            // ✅ FIXED openDetail to handle Single File and Multi File
            
            // 🎬 সিরিজ (মাল্টি-ফাইল) এপিসোড পেজিনেশন স্টেট — প্রতি পেজে কতগুলো এপিসোড দেখাবে সেটা
            // অ্যাডমিন প্যানেল (/panel) বা /setseriespage কমান্ড থেকে আসে (series_per_page সেটিং)
            // order: 'new' = সর্বশেষ এপিসোড আগে (শর্টকাট), 'old' = EP 1 থেকে — ইউজার টগল বাটনে যেকোনো সময় সুইচ করতে পারে
            let seriesState = { files: [], page: 1, perPage: 10, isAdult: false, label: 'EP', order: 'old', tag: '' };

            // এপিসোড নামের ধরন ধরা: সব কোয়ালিটি "EP ..." হলে চিপে "EP 1-10" লেখা হবে, "Part ..." হলে "Part 1-10", নাহলে শুধু "1-10"
            function detectSeriesLabel(files) {
                try {
                    if (files.length && files.every(function(f) { return /^ep\b/i.test((f.quality || '').trim()); })) return 'EP';
                    if (files.length && files.every(function(f) { return /^part\b/i.test((f.quality || '').trim()); })) return 'Part';
                } catch(e) {}
                return '';
            }

            // ⇅ অর্ডার টগল (রেফারেন্সের "Newest first / Oldest first" বাটনের মতো — কিন্তু নিজেদের ডিজাইনে)
            function toggleSeriesOrder() {
                seriesState.order = (seriesState.order === 'new') ? 'old' : 'new';
                renderSeriesPage(1);
            }

            function renderSeriesPage(page) {
                const st = seriesState, perPage = Math.max(1, st.perPage || 10);
                const total = st.files.length;
                const totalPages = Math.max(1, Math.ceil(total / perPage));
                if (page < 1) page = 1;
                if (page > totalPages) page = totalPages;
                st.page = page;
                const desc = (st.order === 'new');
                // 🎯 এই পেজের এপিসোডগুলো: 'old' = EP 1 থেকে ধাপে ধাপে, 'new' = সর্বশেষ (যেমন EP 40) আগে, তারপর 39, 38...
                let pageFiles, lo, hi;
                if (desc) {
                    hi = total - (page - 1) * perPage; lo = Math.max(1, hi - perPage + 1);
                    pageFiles = st.files.slice(Math.max(0, total - page * perPage), total - (page - 1) * perPage).slice().reverse();
                } else {
                    lo = (page - 1) * perPage + 1; hi = Math.min(page * perPage, total);
                    pageFiles = st.files.slice(lo - 1, hi);
                }
                // 🏷️ NEW/END ব্যাজ সর্বশেষ এপিসোডের বাটনে বসবে (রেফারেন্সে EP 7-এ END ছিল — ক্রম উল্টালেও ব্যাজ এপিসোড ফলো করে)
                const newEpId = total ? st.files[total - 1].id : null;
                // এই পেজের এপিসোড বাটনগুলো (অ্যাড-আনলক ফ্লো অপরিবর্তিত) — স্ট্যাগার এন্ট্রি অ্যানিমেশনসহ
                let btnsHtml = pageFiles.map(function(f, i) { 
                    let isFree = f.is_unlocked || isUserVip; 
                    let tagBadge = (st.tag && f.id === newEpId) ? `<span class="ep-tag-badge ${st.tag === 'NEW' ? 'tag-new' : 'tag-end'}">${st.tag}</span>` : '';
                    return `<button class="dl-file-btn ${isFree ? 'unlocked' : ''}" style="--i:${i}" onclick="handleFileClick('${f.id}', ${isFree ? 'true' : 'false'}, ${st.isAdult ? 'true' : 'false'})"><span><i class="fa-solid fa-${isFree ? 'lock-open' : 'lock'}"></i> Download ${f.quality}</span>${tagBadge}</button>`; 
                }).join('');
                // ১টার বেশি পেজ হলে উপরে পেজ-চিপস + তীর নেভিগেশন + অর্ডার টগল বসবে
                if (totalPages > 1) {
                    let chips = '';
                    for (let p = 1; p <= totalPages; p++) {
                        let s, e, range;
                        if (desc) { e = total - (p - 1) * perPage; s = Math.max(1, e - perPage + 1); range = e + '-' + s; }  // নতুন আগে: "EP 47-38" — যেটা আগে দেখায় সেটা আগে
                        else { s = (p - 1) * perPage + 1; e = Math.min(p * perPage, total); range = s + '-' + e; }
                        chips += `<button class="ep-page-chip ${p === page ? 'active' : ''}" onclick="renderSeriesPage(${p})">${st.label ? st.label + ' ' : ''}${range}</button>`;
                    }
                    const orderTxt = desc ? 'নতুন আগে' : 'পুরাতন আগে';
                    const orderIcon = desc ? 'arrow-down-short-wide' : 'arrow-up-short-wide';
                    btnsHtml = `<div class="ep-pagination">
                            <button class="ep-nav-btn" ${page <= 1 ? 'disabled' : ''} onclick="renderSeriesPage(${page - 1})" aria-label="Previous page"><i class="fa-solid fa-chevron-left"></i></button>
                            <div class="ep-chip-row">${chips}</div>
                            <button class="ep-nav-btn" ${page >= totalPages ? 'disabled' : ''} onclick="renderSeriesPage(${page + 1})" aria-label="Next page"><i class="fa-solid fa-chevron-right"></i></button>
                            <button class="ep-order-btn" onclick="toggleSeriesOrder()" title="এপিসোডের ক্রম বদলান"><i class="fa-solid ${orderIcon}"></i> ${orderTxt}</button>
                        </div>
                        <div class="ep-page-indicator"><i class="fa-regular fa-file-lines"></i> পেজ ${page}/${totalPages} &nbsp;•&nbsp; <i class="fa-solid fa-clapperboard"></i> মোট ${total} টি ${st.label === 'Part' ? 'পার্ট' : 'এপিসোড'}</div>` + btnsHtml;
                }
                document.getElementById('fileButtonsContainer').innerHTML = btnsHtml;
                // অ্যাক্টিভ চিপটা চিপ-রো-তে মাঝখানে এনে দেখানো (বড় সিরিজে সুবিধা)
                const row = document.querySelector('.ep-chip-row');
                const activeChip = document.querySelector('.ep-page-chip.active');
                if (row && activeChip) { row.scrollLeft = activeChip.offsetLeft - (row.clientWidth - activeChip.offsetWidth) / 2; }
            }

            function openDetail(index, latestCtx) { 
                let m = currentViewMovies[index]; 
                if(!m) return; 
                document.getElementById('detailImg').src = `/api/image/${m.photo_id}`; 
                // Fix for "undefined" title
                document.getElementById('detailTitle').innerText = m.title || 'Unknown Movie'; 
                // 🏷️ NEW/END ট্যাগ পিল (টাইটেলের পাশে ইউজার সাথে সাথে দেখবে)
                const tagPill = (m.tag === 'NEW') ? '<span class="detail-tag-pill tag-new">NEW</span>' : ((m.tag === 'END') ? '<span class="detail-tag-pill tag-end">END</span>' : '');
                document.getElementById('detailMeta').innerHTML = tagPill + `<span>${m.year || 'N/A'}</span>`; 
                document.getElementById('detailCats').innerHTML = (m.categories || []).map(function(c) { return `<span class="movie-cat-tag">${c}</span>`; }).join(' '); 
                
                let isAdult = m.categories && m.categories.includes("Adult Content");

                // Check if it is a multi-file structure (files array exists)
                if (m.files && Array.isArray(m.files) && m.files.length > 0) {
                    // 🎬 সিরিজ: সব এপিসোড একসাথে না দেখিয়ে পেজে ভাগ করে দেখানো
                    // হোম ফিড/নতুন লিস্ট থেকে খুললে (latestCtx) সর্বশেষ এপিসোড আগে — শর্টকাট;
                    // সার্চ/ক্যাটাগরি/ফেভারিট ইত্যাদি থেকে খুললে EP 1 থেকে শুরু। টগল বাটনে সবাই সুইচ করতে পারে।
                    seriesState.files = m.files; 
                    seriesState.perPage = adSettings.series_per_page || 10; 
                    seriesState.isAdult = !!isAdult; 
                    seriesState.label = detectSeriesLabel(m.files); 
                    seriesState.tag = m.tag || ''; 
                    seriesState.order = latestCtx ? 'new' : 'old'; 
                    renderSeriesPage(1);
                } else {
                    // Handle Single File (The current bot structure)
                    let isFree = isUserVip; 
                    document.getElementById('fileButtonsContainer').innerHTML = `<button class="dl-file-btn ${isFree ? 'unlocked' : ''}" onclick="handleFileClick('${m._id}', ${isFree ? 'true' : 'false'}, ${isAdult ? 'true' : 'false'})"><span><i class="fa-solid fa-${isFree ? 'lock-open' : 'lock'}"></i> Download ${m.quality || 'Full Movie'}</span></button>`;
                }
                
                // 💰 ডাউনলোড সেকশন: সাধারণ মুভিতে 320x50 ব্যানার, ১৮+ মুভিতে অ্যাডাল্ট ব্যানার + স্পন্সর কার্ড
                document.getElementById('detailBannerNormal').style.display = isAdult ? 'none' : 'block';
                document.getElementById('detailBannerAdult').style.display = isAdult ? 'block' : 'none';
                document.getElementById('detailSponsor').innerHTML = sponsorCardHTML(isAdult);
                document.getElementById('detailModal').style.display = 'flex'; 
            }
            
            function handleFileClick(fileId, isFree, isAdult) { activeFileId = fileId; activeIsAdult = isAdult; if(isFree) { sendFileRequest(fileId); } else { closeModal('detailModal'); resetAdModal(); document.getElementById('adModal').style.display = 'flex'; } }
            
            // 💰 অ্যাড রাউন্ড সিস্টেম: ad_count সেটিং অনুযায়ী ১টির বেশি অ্যাড দেখানো যায় + লিংক রোটেশন (Adsterra ↔ Monetag)
            function resetAdModal() {
                adStartTime = 0; adRound = 0; adAwayMs = 0; adAwayStart = null; adWasHidden = false;
                if (adCountdownTimer) { clearInterval(adCountdownTimer); adCountdownTimer = null; }
                let stepEl = document.getElementById('adStepText');
                let warn = ' ⚠️ সময়ের আগে ফিরে এলে আবার শুরু থেকে দেখতে হবে!';
                if(adSettings.ad_count > 1) { stepEl.innerHTML = `আপনাকে মোট <b>${adSettings.ad_count}টি</b> বিজ্ঞাপন দেখতে হবে। প্রতিটি লিংকে ক্লিক করে কমপক্ষে <b>${adSettings.ad_wait} সেকেন্ড</b> অপেক্ষা করে ফিরে আসুন.${warn}`; }
                else { stepEl.innerHTML = `লিংকে ক্লিক করে বিজ্ঞাপনটি দেখুন এবং কমপক্ষে <b>${adSettings.ad_wait} সেকেন্ড</b> অপেক্ষা করে ফিরে এসে নিচের বাটনে ক্লিক করুন.${warn}`; }
                document.getElementById('adClickBtn').innerText = 'বিজ্ঞাপন খুলুন';
                document.getElementById('adClickBtn').style.display = 'block';
                document.getElementById('adVerifyBtn').style.display = 'none';
                document.getElementById('adTryAgainBtn').style.display = 'none';
            }
            
            // 🔁 ৩০ মিনিট রোটেশন: সার্ভারের অ্যাক্টিভ লিংক ব্যবহার হয়; সেটিং না পেলে ক্লায়েন্ট-সাইডে সময় ধরে রোটেট করে
            function getActiveLink(isAdult) {
                let pool = (isAdult && ADULT_DIRECT_LINKS && ADULT_DIRECT_LINKS.length > 0) ? ADULT_DIRECT_LINKS : (DIRECT_LINKS && DIRECT_LINKS.length > 0 ? DIRECT_LINKS : null);
                if (!pool) return null;
                let serverLink = isAdult ? adSettings.active_adult_link : adSettings.active_link;
                if (serverLink && pool.indexOf(serverLink) !== -1) return serverLink;
                return pool[Math.floor(Date.now() / 1800000) % pool.length];
            }
            
            // 🔥 স্পন্সর অ্যাড কার্ড — ডাউনলোড বাটনের মত সাইজ, এনগেজমেন্ট ক্যাপশন ("সারপ্রাইজ") যাতে মানুষ ক্লিক করতে চায়;
            // ক্লিক করলে অ্যাক্টিভ ডাইরেক্ট লিংক খোলে (হোম ফিড + ডাউনলোড পপ-আপ)
            function sponsorCardHTML(isAdult) {
                let link = getActiveLink(isAdult);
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

            function openAdLink() {
                document.getElementById('adClickBtn').style.display = 'none';
                let linkToOpen = getActiveLink(activeIsAdult);
                if (!linkToOpen) {
                    // কোনো অ্যাড লিংক সেট করা নেই → সরাসরি আনলক (ইউজার যেন আটকে না থাকে)
                    finishAdRounds();
                    return;
                }
                // 🔁 রোটেশন: এই মুহূর্তের অ্যাক্টিভ লিংক (৩০ মিনিট পর পর সার্ভার নিজে থেকে বদলায়)
                tg.openLink(linkToOpen);
                adStartTime = Date.now();
                // 🛡️ অ্যাড খুলল — এখন থেকে শুধু অ্যাড পেজে থাকার সময় গোনা হবে
                adAwayMs = 0; adAwayStart = Date.now(); adWasHidden = false;
                let vBtn = document.getElementById('adVerifyBtn');
                vBtn.style.display = 'block';
                vBtn.disabled = true;
                vBtn.innerText = `⏳ অপেক্ষা করুন ${adSettings.ad_wait}s`;
                if (adCountdownTimer) clearInterval(adCountdownTimer);
                adCountdownTimer = setInterval(() => {
                    // 🛡️ ওয়াচডগ: অ্যাপ দৃশ্যমান কিন্তু ট্র্যাকিং এখনো "অ্যাডে আছে" — visibilitychange মিস হলেও ফিরে-আসা ধরা পড়বে
                    if (!document.hidden && adWasHidden && adAwayStart !== null) { adUserReturned(); return; }
                    let remain = adRemainSec();
                    if (remain <= 0) {
                        if (!document.hidden) { vBtn.disabled = false; vBtn.innerText = '✅ অ্যাড দেখে ফিরে এসেছি'; }
                    }
                    else if (!document.hidden) { vBtn.innerText = `⏳ অপেক্ষা করুন ${remain}s`; }
                }, 1000);
            }
            
            function checkAdWatched() {
                if (adStartTime === 0) return;
                let elapsed = adTotalAway();  // 🛡️ শুধু অ্যাড পেজে কাটানো সময়
                if (elapsed >= adSettings.ad_wait * 1000) {
                    adRound++;
                    if (adRound >= adSettings.ad_count) {
                        finishAdRounds();
                    } else {
                        // পরের অ্যাড রাউন্ড
                        tg.showAlert(`✅ দারুণ! এবার পরের বিজ্ঞাপনটি দেখুন (${adRound + 1}/${adSettings.ad_count})`);
                        document.getElementById('adVerifyBtn').style.display = 'none';
                        let oBtn = document.getElementById('adClickBtn');
                        oBtn.style.display = 'block';
                        oBtn.innerText = `বিজ্ঞাপন ${adRound + 1}/${adSettings.ad_count} খুলুন`;
                    }
                } else {
                    let remaining = adRemainSec();
                    tg.showAlert(`⚠️ আপনি সময়ের আগেই ফিরে এসেছেন! বিজ্ঞাপন পুরো ${adSettings.ad_wait} সেকেন্ড থাকতে হবে। (${remaining}s বাকি ছিল)`);
                    document.getElementById('adVerifyBtn').style.display = 'none';
                    document.getElementById('adTryAgainBtn').style.display = 'block';
                }
            }

            function finishAdRounds() {
                adStartTime = 0; adAwayMs = 0; adAwayStart = null;
                if (adCountdownTimer) { clearInterval(adCountdownTimer); adCountdownTimer = null; }
                closeModal('adModal');
                sendFileRequest(activeFileId);
            }

            // 🛡️ অ্যান্টি-বাইপাস মূল চেক: ইউজার অ্যাড থেকে অ্যাপে ফিরে এলেই চেক হয় —
            // পুরো wait সেকেন্ড অ্যাডে থাকলে ভেরিফাই চালু হয়, আগে ফিরলে এলার্ট + আবার শুরু থেকে অ্যাড দেখতে হবে
            function adUserReturned() {
                if (adStartTime === 0) return;
                if (adAwayStart !== null) { adAwayMs += Date.now() - adAwayStart; adAwayStart = null; }
                let remain = adRemainSec();
                let vBtn = document.getElementById('adVerifyBtn');
                if (remain <= 0) {
                    if (adCountdownTimer) { clearInterval(adCountdownTimer); adCountdownTimer = null; }
                    vBtn.disabled = false; vBtn.style.display = 'block'; vBtn.innerText = '✅ অ্যাড দেখে ফিরে এসেছি';
                } else {
                    resetAdModal();
                    tg.showAlert(`⚠️ আপনি সময়ের আগেই ফিরে এসেছেন! বিজ্ঞাপন পুরো ${adSettings.ad_wait} সেকেন্ড থাকতে হবে। (${remain}s বাকি ছিল)`);
                }
            }

            document.addEventListener('visibilitychange', function() {
                if (adStartTime === 0) return;  // অ্যাড ফেজ চলছে না
                if (document.hidden) { adAwayStart = Date.now(); adWasHidden = true; }
                else { adUserReturned(); }
            });

            async function sendFileRequest(fileId) { try { const res = await fetch('/api/send', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({userId: uid, movieId: fileId, initData: INIT_DATA})}); const data = await res.json(); if(data.ok) { closeModal('detailModal'); document.getElementById('successModal').style.display = 'flex'; fetchUserInfo(); } else if(data.new_user) { closeModal('detailModal'); document.getElementById('newUserBotLink').href = 'https://t.me/' + (data.bot_username || BOT_USERNAME) + '?start=' + data.movie_id; document.getElementById('newUserModal').style.display = 'flex'; } else { tg.showAlert("⚠️ Failed!"); } } catch(e) {} }
            async function loadFavorites() { const list = document.getElementById('movieListFav'); list.innerHTML = '<div class="skeleton"></div>'; try { const res = await fetch('/api/favs/' + uid); const data = await res.json(); userFavs = data.map(function(m) { return m._id; }); currentViewMovies = data; list.innerHTML = data.length > 0 ? data.map(function(m, index) { return createMovieCard(m, index); }).join('') : '<p style="text-align:center; color:#64748b; padding:30px;">কোনো ফেভারিট নেই!</p>'; } catch(e) {} }
            async function toggleFav(title, btnEl) { try { const res = await fetch('/api/fav/toggle', { method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({uid: uid, title: title, initData: INIT_DATA})}); const data = await res.json(); if(data.isFav) { btnEl.classList.add('active'); userFavs.push(title); } else { btnEl.classList.remove('active'); userFavs = userFavs.filter(function(t) { return t !== title; }); } } catch(e) {} }
            async function loadSurprise() { try { const res = await fetch('/api/random'); const data = await res.json(); if(data.movie) { currentViewMovies = [data.movie]; openDetail(0); } else { tg.showAlert("⚠️ ডাটাবেসে কোনো মুভি নেই!"); } } catch(e) {} }
            document.getElementById('searchInput').addEventListener('focus', function() { document.querySelector('.nav-item:nth-child(2)').click(); setTimeout(function() { document.getElementById('searchInputMain').focus(); }, 100); });
            
            // ⚙️ অ্যাড সেটিং লোড (ad_count / ad_wait / series_per_page — অ্যাডমিন /setadcount, /setadwait, /setseriespage দিয়ে বদলাতে পারে)
            async function loadAdSettings() { try { const res = await fetch('/api/settings/public'); const s = await res.json(); adSettings.ad_count = Math.max(1, s.ad_count || 1); adSettings.ad_wait = Math.max(5, s.ad_wait || 10); adSettings.series_per_page = Math.min(50, Math.max(1, s.series_per_page || 10)); } catch(e) {} }
            
            // 🔗 ডিপ-লিংক: ব্রডকাস্ট/লগ পোস্টের Watch Now বাটনে ?open=<movie_id> বা ?startapp=<movie_id> থাকে —
            // 🎯 নতুন-পুরাতন সব ইউজারই প্রথমে "ফাইলটি প্রস্তুত!" মেসেজ দেখবে; Watch Now চাপলে
            // একবার অ্যাক্টিভ স্পন্সর লিংক খুলে (ইনকাম), ফিরে এসে আবার চাপলে সরাসরি ফাইলের পেজে যাবে।
            let gateMovie = null; let gateStep = 0;
            async function openFromDeepLink() {
                try {
                    let openId = new URLSearchParams(window.location.search).get('open') || (tg.initDataUnsafe && tg.initDataUnsafe.start_param) || '';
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
                let q = (m.files && m.files[0] && m.files[0].quality) ? ' [' + m.files[0].quality + ']' : '';
                document.getElementById('gateMovieTitle').innerText = (m.title || 'Movie') + q;
                document.getElementById('gateWatchBtn').innerText = '🎬 Watch Now';
                document.getElementById('fileGateModal').style.display = 'flex';
            }
            
            function gateNextStep() {
                let btn = document.getElementById('gateWatchBtn');
                if (gateStep === 0) {
                    // প্রথম ক্লিকে স্পন্সর (Adsterra/Monetag) লিংক খুলবে — নতুন-পুরাতন সব ইউজারের জন্যই ইনকাম
                    let isAdult = gateMovie && gateMovie.is_adult;
                    let link = getActiveLink(isAdult);
                    if (link) tg.openLink(link);
                    gateStep = 1;
                    btn.innerText = '✅ ফাইলটি দেখুন';
                } else {
                    closeModal('fileGateModal');
                    if (gateMovie) openDetail(0);
                }
            }
            
            // ⚙️ অ্যাড সেটিং লোড (ad_count / ad_wait / series_per_page / অ্যাক্টিভ লিংক — অ্যাডমিন কমান্ডে বদলালে ৫ মিনিটে ধরা পড়ে)
            async function loadAdSettings() { try { const res = await fetch('/api/settings/public'); const s = await res.json(); adSettings.ad_count = Math.max(1, s.ad_count || 1); adSettings.ad_wait = Math.max(5, s.ad_wait || 10); adSettings.series_per_page = Math.min(50, Math.max(1, s.series_per_page || 10)); adSettings.active_link = s.active_link || ''; adSettings.active_adult_link = s.active_adult_link || ''; } catch(e) {} }
            
            // বুটস্ট্র্যাপ অর্ডার: আগে ডিপ-লিংক চেক (is_new ঠিক করার জন্য), তারপর ইউজার রেজিস্ট্রেশন ও লিস্ট লোড
            (async function(){ await openFromDeepLink(); loadAdSettings(); fetchUserInfo(); loadHomeMovies(1); loadFavorites(); loadTrending(); setInterval(loadAdSettings, 5*60*1000); })();
        </script>
    </body></html>'''
    
    html_code = html_code.replace("__DL_JSON__", dl_json)
    html_code = html_code.replace("__ADL_JSON__", adl_json)
    html_code = html_code.replace("__BOT_TOKEN__", TOKEN)
    html_code = html_code.replace("__BOT_USERNAME__", BOT_USERNAME)
    html_code = html_code.replace("__BANNER_AD__", BANNER_AD_JS)
    html_code = html_code.replace("__BANNER_320__", BANNER_AD_JS_320)
    html_code = html_code.replace("__BANNER_ADULT__", BANNER_AD_JS_ADULT)
    return HTMLResponse(html_code)

# ==========================================
# 10. Main Web App APIs
# ==========================================

# ✅ UptimeRobot এর জন্য Health Check Route
@app.get("/ping")
async def ping():
    return {"status": "ok"}

# ✅ প্রতি 14 মিনিটে নিজেকে পিং করার সিস্টেম
async def self_pinger():
    import asyncio
    while True:
        try:
            async with aiohttp.ClientSession() as session:
                url = "https://bdviralbot.onrender.com/ping"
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
    is_admin = (uid == OWNER_ID)
    
    return {
        "vip": is_vip,
        "is_admin": is_admin
    }

# ✅ Pagination API Updated
@app.get("/api/list")
async def list_movies(page: int = 1, q: str = "", uid: int = 0, cat: str = "Home"):
    if uid in banned_cache: return {"movies": [], "total_pages": 0}
    limit = 20
    unlocked_ids = []
    if uid != 0:
        time_limit = datetime.datetime.utcnow() - datetime.timedelta(hours=24)
        async for u in db.user_unlocks.find({"user_id": uid, "unlocked_at": {"$gt": time_limit}}): unlocked_ids.append(u["movie_id"])
    match_stage = {}
    if q: match_stage["title"] = {"$regex": q, "$options": "i"}
    if cat and cat != "Home": match_stage["categories"] = {"$in": [cat]}
    
    total_unique_titles = len(await db.movies.distinct("title", match_stage))
    total_pages = math.ceil(total_unique_titles / limit)
    
    pipeline = [
        {"$match": match_stage}, 
        {"$group": {"_id": "$title", "photo_id": {"$first": "$photo_id"}, "clicks": {"$sum": "$clicks"}, "created_at": {"$max": "$created_at"}, "year": {"$first": "$year"}, "categories": {"$first": "$categories"}, "files": {"$push": {"id": {"$toString": "$_id"}, "quality": {"$ifNull": ["$quality", "Main"]}}}}}, 
        {"$sort": {"created_at": -1}}, {"$skip": (page - 1) * limit}, {"$limit": limit},
        {"$addFields": {"title": "$_id"}}  # <--- এই লাইনটি যোগ করা হয়েছে
    ]
    movies = await db.movies.aggregate(pipeline).to_list(limit)
    for m in movies:
        m["files"] = sort_series_files(m["files"])  # 🎬 এপিসোড ন্যাচারাল সর্ট (EP 1,2,...10)
        m["is_adult"] = "Adult Content" in m.get("categories", [])
        # নিচের লাইনে movie_id কনভার্সন করা হয়েছে, এটি ঠিক আছে কিন্তু চেক করে দেখুন
        for f in m["files"]: 
            # ফাইল আনলক চেক
            f["is_unlocked"] = f["id"] in unlocked_ids
    await attach_series_tags(movies)  # 🏷️ NEW/END ট্যাগ এমবেড
    return {"movies": movies, "total_pages": total_pages}

@app.get("/api/random")
async def get_random_movie():
    try:
        # ডাটাবেস থেকে র‍্যান্ডমলি ১টি মুভি আনা
        movie = await db.movies.aggregate([{"$sample": {"size": 1}}]).to_list(1)
        if movie:
            m = movie[0]
            m["_id"] = str(m["_id"]) # ObjectId কে স্ট্রিং-এ কনভার্ট করা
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
        if uid != 0:
            time_limit = datetime.datetime.utcnow() - datetime.timedelta(hours=24)
            async for u in db.user_unlocks.find({"user_id": uid, "unlocked_at": {"$gt": time_limit}}):
                unlocked_ids.append(u["movie_id"])
            is_new = (await db.user_unlocks.find_one({"user_id": uid}) is None)
        movie = await db.movies.find_one({"_id": ObjectId(movie_id)})
        if not movie: return {"movie": None, "is_new": False}
        # একই টাইটেলের সব ফাইল একত্র করা (লিস্ট API-এর গ্রুপ ফরম্যাটেই)
        pipeline = [
            {"$match": {"title": movie["title"]}},
            {"$group": {"_id": "$title", "photo_id": {"$first": "$photo_id"}, "clicks": {"$sum": "$clicks"}, "created_at": {"$max": "$created_at"}, "year": {"$first": "$year"}, "categories": {"$first": "$categories"}, "files": {"$push": {"id": {"$toString": "$_id"}, "quality": {"$ifNull": ["$quality", "Main"]}}}}}
        ]
        movies = await db.movies.aggregate(pipeline).to_list(1)
        if not movies: return {"movie": None}
        m = movies[0]; m["title"] = m["_id"]; m["is_adult"] = "Adult Content" in m.get("categories", [])
        m["files"] = sort_series_files(m["files"])  # 🎬 এপিসোড ন্যাচারাল সর্ট
        for f in m["files"]: f["is_unlocked"] = f["id"] in unlocked_ids
        await attach_series_tags([m])  # 🏷️ NEW/END ট্যাগ এমবেড
        return {"movie": m, "is_new": is_new}
    except Exception as e:
        return {"movie": None, "is_new": False}

# ✅ পাবলিক সেটিংস: ওয়েব অ্যাপ কতগুলো অ্যাড (ad_count) ও কত সেকেন্ড (ad_wait) দেখাবে সেটা জানার জন্য
@app.get("/api/settings/public")
async def get_public_settings():
    try:
        ac = await db.settings.find_one({"id": "ad_count"}); ad_count = ac.get("value", 1) if ac else 1
        aw = await db.settings.find_one({"id": "ad_wait"}); ad_wait = aw.get("value", 10) if aw else 10
        sp_cfg = await db.settings.find_one({"id": "series_per_page"}); series_pp = sp_cfg.get("value", 10) if sp_cfg else 10
        dl_cfg = await db.settings.find_one({"id": "direct_links"}); links = dl_cfg.get("links", []) if dl_cfg else []
        adl_cfg = await db.settings.find_one({"id": "adult_direct_links"}); alinks = adl_cfg.get("links", []) if adl_cfg else []
        # 🔁 ৩০ মিনিট রোটেশন: এই মুহূর্তের অ্যাক্টিভ লিংক সার্ভার থেকে ঠিক করে পাঠানো হয়
        return {"ad_count": max(1, int(ad_count or 1)), "ad_wait": max(5, int(ad_wait or 10)),
                "series_per_page": min(50, max(1, int(series_pp or 10))),
                "active_link": pick_active_link(links) or "", "active_adult_link": pick_active_link(alinks) or "",
                "rotation_minutes": ROTATION_SECONDS // 60}
    except:
        return {"ad_count": 1, "ad_wait": 10, "series_per_page": 10, "active_link": "", "active_adult_link": "", "rotation_minutes": 30}

# 🎬 সিরিজ পেজিনেশন সেটিং (অ্যাডমিন প্যানেল /panel থেকে কন্ট্রোল): প্রতি পেজে কতগুলো এপিসোড দেখাবে
@app.get("/api/admin/series-per-page")
async def get_series_per_page(auth: bool = Depends(verify_admin)):
    cfg = await db.settings.find_one({"id": "series_per_page"})
    return {"ok": True, "value": min(50, max(1, int(cfg.get("value", 10)))) if cfg else 10}

@app.post("/api/admin/series-per-page")
async def set_series_per_page(value: int = Body(..., embed=True), auth: bool = Depends(verify_admin)):
    v = min(50, max(1, int(value)))
    await db.settings.update_one({"id": "series_per_page"}, {"$set": {"value": v}}, upsert=True)
    return {"ok": True, "value": v}

# 🏷️ সিরিজ ট্যাগ (NEW/END) — অ্যাডমিন প্যানেল থেকে সেট/সরানো; পুরো সিরিজ (একই টাইটেল) একটাই ট্যাগ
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
    return {"ok": True, "title": title, "tag": tag}

@app.get("/api/image/{photo_id}")
async def get_image(photo_id: str):
    try:
        cache = await db.file_cache.find_one({"photo_id": photo_id})
        now = datetime.datetime.utcnow()
        if cache and cache.get("expires_at", now) > now: file_path = cache["file_path"]
        else:
            file_info = await bot.get_file(photo_id); file_path = file_info.file_path
            await db.file_cache.update_one({"photo_id": photo_id}, {"$set": {"file_path": file_path, "expires_at": now + datetime.timedelta(hours=1)}}, upsert=True)
        file_url = f"https://api.telegram.org/file/bot{TOKEN}/{file_path}"
        return RedirectResponse(url=file_url)
    except: return RedirectResponse(url="https://via.placeholder.com/110x160")

# ✅ Rate Limiter / Queue System added to prevent Telegram Ban
send_semaphore = asyncio.Semaphore(20)

class SendRequestModel(BaseModel):
    userId: int; movieId: str; initData: str

# 📦 কমন ডেলিভারি হেল্পার: ওয়েব অ্যাপের /api/send এবং /start এর পেন্ডিং ডেলিভারি — দুই জায়গায় একই ক্যাপশন/লজিক
# রিটার্ন: (সফল হলো কিনা, ফেলের কারণ) — 'forbidden' মানে ইউজার বটকে এখনো START করেনি
async def deliver_movie_file(uid: int, m: dict):
    now = datetime.datetime.utcnow()
    user_data = await db.users.find_one({"user_id": uid})
    is_vip = user_data and user_data.get("vip_until", now) > now
    protect_cfg = await db.settings.find_one({"id": "protect_content"})
    is_protected = protect_cfg.get("status", False) if protect_cfg else False
    time_cfg = await db.settings.find_one({"id": "del_time"})
    del_minutes = time_cfg['minutes'] if time_cfg else 60
    tg_cfg = await db.settings.find_one({"id": "tg_link"})
    tg_link = tg_cfg.get("url", "https://t.me/addlist/MwbWNafSFK4yZjhl") if tg_cfg else "https://t.me/addlist/MwbWNafSFK4yZjhl"

    base_caption = f"🎥 <b>{m['title']} [{m.get('quality', '')}]</b>\n\n📥 Join: {tg_link}"
    if is_vip:
        caption = base_caption + "\n\n💎 VIP সুবিধা: এই ফাইলটি কখনো ডিলিট হবে না!"
    else:
        caption = base_caption + f"\n\n⏳ সতর্কতা: সিকিউরিটির জন্য এই ভিডিওটি {del_minutes} মিনিট পর অটোমেটিক ডিলিট হয়ে যাবে!"

    try:
        sent_msg = None
        try:
            if m.get("file_type") == "video":
                sent_msg = await bot.send_video(uid, m['file_id'], caption=caption, parse_mode="HTML", protect_content=is_protected)
            else:
                sent_msg = await bot.send_document(uid, m['file_id'], caption=caption, parse_mode="HTML", protect_content=is_protected)
        except TelegramRetryAfter as e:
            await asyncio.sleep(e.retry_after + 1)
            if m.get("file_type") == "video":
                sent_msg = await bot.send_video(uid, m['file_id'], caption=caption, parse_mode="HTML", protect_content=is_protected)
            else:
                sent_msg = await bot.send_document(uid, m['file_id'], caption=caption, parse_mode="HTML", protect_content=is_protected)
        if sent_msg:
            if not is_vip:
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

    async with send_semaphore:
        try:
            m = await db.movies.find_one({"_id": ObjectId(d.movieId)})
            if not m:
                return {"ok": False, "msg": "Movie not found"}

            now = datetime.datetime.utcnow()
            ok, reason = await deliver_movie_file(d.userId, m)
            if ok:
                await db.movies.update_one({"_id": ObjectId(d.movieId)}, {"$inc": {"clicks": 1}})
                await db.user_unlocks.update_one({"user_id": d.userId, "movie_id": d.movieId}, {"$set": {"unlocked_at": now}}, upsert=True)
                return {"ok": True}
            if reason == "forbidden":
                # 🎯 নতুন ইউজার: অ্যাড দেখা শেষ করেছে কিন্তু বটকে START করেনি →
                # ফাইলটি পেন্ডিং সেভ হলো। "বটে যান" চেপে START করলেই এই ফাইল অটোমেটিক ডেলিভারি হবে।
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
    pipeline = [{"$match": {"title": {"$in": fav_titles}}}, {"$group": {"_id": "$title", "photo_id": {"$first": "$photo_id"}, "year": {"$first": "$year"}, "categories": {"$first": "$categories"}, "files": {"$push": {"id": {"$toString": "$_id"}, "quality": {"$ifNull": ["$quality", "Main"]}}}}}]
    movies = await db.movies.aggregate(pipeline).to_list(len(fav_titles))
    for m in movies:
        m["files"] = sort_series_files(m["files"])  # 🎬 এপিসোড ন্যাচারাল সর্ট
        m["is_adult"] = "Adult Content" in m.get("categories", [])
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
    res = await db.payments.insert_one({"user_id": data.uid, "method": data.method, "trx_id": data.trx_id, "amount": data.price, "days": data.days, "status": "pending"})
    try:
        builder = InlineKeyboardBuilder()
        builder.button(text="✅ Approve", callback_data=f"trx_approve_{res.inserted_id}")
        builder.button(text="❌ Reject", callback_data=f"trx_reject_{res.inserted_id}")
        await bot.send_message(OWNER_ID, f"💰 <b>Payment!</b>\n👤 <code>{data.uid}</code>\n🏦 {data.method.upper()}\n🧾 <code>{data.trx_id}</code>\n💵 {data.price} BDT", parse_mode="HTML", reply_markup=builder.as_markup())
    except: pass
    return {"ok": True}

# ==========================================
# 11. Main Application Startup
# ==========================================
async def start():
    await init_db()
    await load_admins()
    await load_banned_users()
    await seed_default_ads()
    await load_log_channel()
    port = int(os.getenv("PORT", 8000))
    config = uvicorn.Config(app, host="0.0.0.0", port=port, loop="asyncio")
    server = uvicorn.Server(config)
    asyncio.create_task(auto_delete_worker())
    await bot.delete_webhook(drop_pending_updates=True)
    await asyncio.gather(server.serve(), dp.start_polling(bot))

if __name__ == "__main__": 
    loop = asyncio.get_event_loop()
    loop.run_until_complete(start())
