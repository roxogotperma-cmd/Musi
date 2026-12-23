import os
import re
import json
import time
import shutil
import asyncio
import logging
from functools import partial

from aiohttp import web
from yt_dlp import YoutubeDL
from pyrogram import Client, filters, idle
from pyrogram.enums import ChatMemberStatus
from pyrogram.types import (
    BotCommand,
    InlineKeyboardButton as Btn,
    InlineKeyboardMarkup as Markup,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("musicbot")

# ---------------------------------------------------------------- config
API_ID = int(os.environ["API_ID"])
API_HASH = os.environ["API_HASH"]
BOT_TOKEN = os.environ["BOT_TOKEN"]
SESSION_STRING = os.getenv("SESSION_STRING")  # assistant account (VC ke liye)
GENIUS_TOKEN = os.getenv("GENIUS_TOKEN")  # lyrics (optional)
SPOTIFY_ID = os.getenv("SPOTIFY_CLIENT_ID")  # spotify link support (optional)
SPOTIFY_SECRET = os.getenv("SPOTIFY_CLIENT_SECRET")
MAX_MINUTES = int(os.getenv("MAX_MINUTES", "15"))  # download limit
COOLDOWN = 3  # seconds per user
CACHE_FILE = "cache.json"

# cookies (optional): Render "Secret Files" me cookies.txt daalo
COOKIES_SRC = os.getenv("COOKIES_FILE", "/etc/secrets/cookies.txt")
COOKIES = None
if os.path.exists(COOKIES_SRC):
    COOKIES = "/tmp/cookies.txt"
    shutil.copy(COOKIES_SRC, COOKIES)

bot = Client("bot", api_id=API_ID, api_hash=API_HASH, bot_token=BOT_TOKEN, in_memory=True)
assistant = None
call = None
if SESSION_STRING:
    from pytgcalls import PyTgCalls
    from pytgcalls.types import MediaStream, AudioQuality, StreamEnded

    assistant = Client(
        "assistant", api_id=API_ID, api_hash=API_HASH,
        session_string=SESSION_STRING, in_memory=True,
    )
    call = PyTgCalls(assistant)

genius = None

if GENIUS_TOKEN:
    import lyricsgenius

    genius = lyricsgenius.Genius(GENIUS_TOKEN)
    genius.verbose = False
    genius.remove_section_headers = True
    genius.skip_non_songs = True
    genius.timeout = 15

sp = None
if SPOTIFY_ID and SPOTIFY_SECRET:
    import spotipy
    from spotipy.oauth2 import SpotifyClientCredentials

    sp = spotipy.Spotify(
        auth_manager=SpotifyClientCredentials(client_id=SPOTIFY_ID, client_secret=SPOTIFY_SECRET)
    )

# ---------------------------------------------------------------- helpers
YT_RE = re.compile(r"(?:v=|youtu\.be/|shorts/)([\w-]{11})")
SP_RE = re.compile(r"open\.spotify\.com/(?:intl-\w+/)?track/(\w+)")

try:
    with open(CACHE_FILE) as f:
        CACHE = json.load(f)
except Exception:
    CACHE = {}

QUEUES = {}  # chat_id -> [ {vid,title,duration,by} ]
LAST_USE = {}


def save_cache():
    try:
        with open(CACHE_FILE, "w") as f:
            json.dump(CACHE, f)
    except Exception as e:
        log.warning("cache save failed: %s", e)


async def run(fn, *args):
    return await asyncio.get_running_loop().run_in_executor(None, partial(fn, *args))


def fmt(sec):
    sec = int(sec or 0)
    return f"{sec // 60}:{sec % 60:02d}"


def limited(uid):
    now = time.time()
    if now - LAST_USE.get(uid, 0) < COOLDOWN:
        return True
    LAST_USE[uid] = now
    return False


def arg_of(m):
    parts = (m.text or "").split(None, 1)
    if len(parts) > 1:
        return parts[1].strip()
    if m.reply_to_message and m.reply_to_message.text:
        return m.reply_to_message.text.strip()
    return ""


def uid_of(m):
    return m.from_user.id if m.from_user else m.chat.id


def base_opts():
    o = {"quiet": True, "no_warnings": True, "noplaylist": True, "socket_timeout": 20}
    if COOKIES:
        o["cookiefile"] = COOKIES
    return o


# ---------------------------------------------------------------- youtube
def yt_search(query, n=5):
    with YoutubeDL({**base_opts(), "extract_flat": True}) as y:
        r = y.extract_info(f"ytsearch{n}:{query}", download=False)
    out = []
    for e in r.get("entries", []):
        if not e:
            continue
        out.append({
            "vid": e["id"],
            "title": e.get("title") or "Unknown",
            "duration": e.get("duration") or 0,
        })
    return out


def yt_stream(vid):
    with YoutubeDL({**base_opts(), "format": "bestaudio/best"}) as y:
        i = y.extract_info(f"https://www.youtube.com/watch?v={vid}", download=False)
    return {"url": i["url"], "title": i.get("title") or "Unknown", "duration": i.get("duration") or 0}


def yt_download(vid):
    url = f"https://www.youtube.com/watch?v={vid}"
    with YoutubeDL({**base_opts(), "format": "bestaudio/best"}) as y:
        meta = y.extract_info(url, download=False)
    if (meta.get("duration") or 0) > MAX_MINUTES * 60:
        raise ValueError(f"Song {MAX_MINUTES} min se lamba hai")
    os.makedirs("/tmp/dl", exist_ok=True)
    opts = {
        **base_opts(),
        "format": "bestaudio/best",
        "outtmpl": f"/tmp/dl/{vid}.%(ext)s",
        "postprocessors": [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}
        ],
    }
    with YoutubeDL(opts) as y:
        info = y.extract_info(url, download=True)
    return f"/tmp/dl/{vid}.mp3", info


async def resolve(text):
    """-> ('id', video_id) | ('q', query) | ('err', message)"""
    m = YT_RE.search(text)
    if m:
        return "id", m.group(1)
    m = SP_RE.search(text)
    if m:
        if not sp:
            return "err", "Spotify link ke liye SPOTIFY_CLIENT_ID/SECRET set karo."
        try:
            t = await run(sp.track, m.group(1))
            return "q", f"{t['name']} {t['artists'][0]['name']}"
        except Exception as e:
            log.warning("spotify error: %s", e)
            return "err", "Spotify se song nahi nikal paya."
    return "q", text


# ---------------------------------------------------------------- song (mp3 bhejna)
async def send_song(client, chat_id, vid, reply_to=None):
    c = CACHE.get(vid)
    if c:
        try:
            await client.send_audio(
                chat_id, c["file_id"], caption=f"🎵 {c['title']}", reply_to_message_id=reply_to
            )
            return
        except Exception as e:
            log.info("cache miss (%s), re-download", e)
            CACHE.pop(vid, None)
    st = await client.send_message(chat_id, "⬇️ Download ho raha hai...")
    path = None
    try:
        path, info = await run(yt_download, vid)
        if os.path.getsize(path) > 49 * 1024 * 1024:
            raise ValueError("File 50MB se badi hai, Telegram bhejne nahi dega")
        title = info.get("title") or "Song"
        m = await client.send_audio(
            chat_id, path, title=title, performer=info.get("uploader"),
            duration=int(info.get("duration") or 0), caption=f"🎵 {title}",
            reply_to_message_id=reply_to,
        )
        CACHE[vid] = {"file_id": m.audio.file_id, "title": title}
        save_cache()
        await st.delete()
    except Exception as e:
        log.exception("send_song failed")
        await st.edit(f"❌ Nahi ho paya: {e}")
    finally:
        if path and os.path.exists(path):
            os.remove(path)


# ---------------------------------------------------------------- basic commands
HELP = (
    "🎵 **Music Bot**\n\n"
    "/song <naam ya link> - song dhundho aur mp3 bhejo\n"
    "/lyrics <naam> - lyrics\n\n"
    "**Group Voice Chat:**\n"
    "/play <naam ya link> - VC me bajao\n"
    "/queue - queue dekho\n"
    "/np - ab kya baj raha hai\n"
    "/skip, /pause, /resume, /end - (sirf admin)\n\n"
    "YouTube aur Spotify track links bhi chalte hain."
)


@bot.on_message(filters.command(["start", "help"]))
async def start_cmd(c, m):
    await m.reply(HELP)


@bot.on_message(filters.command(["song", "s"]))
async def song_cmd(c, m):
    q = arg_of(m)
    if not q:
        return await m.reply("Aise likho: /song kesariya")
    if limited(uid_of(m)):
        return await m.reply("⏳ Thoda ruko...")
    wait = await m.reply("🔎 Dhundh raha hu...")
    kind, val = await resolve(q)
    if kind == "err":
        return await wait.edit(val)
    if kind == "id":
        await wait.delete()
        return await send_song(c, m.chat.id, val, m.id)
    try:
        res = await run(yt_search, val)
    except Exception as e:
        log.exception("search failed")
        return await wait.edit(f"❌ Search fail: {e}")
    if not res:
        return await wait.edit("Kuch nahi mila 😕")
    lines = [f"{i + 1}. {r['title']} [{fmt(r['duration'])}]" for i, r in enumerate(res)]
    kb = [[Btn(str(i + 1), callback_data=f"dl:{r['vid']}") for i, r in enumerate(res)]]
    await wait.edit("Kaunsa bhejun?\n\n" + "\n".join(lines), reply_markup=Markup(kb))


@bot.on_callback_query(filters.regex(r"^dl:"))
async def dl_cb(c, cb):
    await cb.answer("Bhej raha hu...")
    await send_song(c, cb.message.chat.id, cb.data[3:])


@bot.on_message(filters.command("lyrics"))
async def lyrics_cmd(c, m):
    if not genius:
        return await m.reply("Lyrics ke liye GENIUS_TOKEN set karo.")
    q = arg_of(m)
    if not q and QUEUES.get(m.chat.id):
        q = QUEUES[m.chat.id][0]["title"]
    if not q:
        return await m.reply("Aise likho: /lyrics song name")
    wait = await m.reply("🔎 Lyrics dhundh raha hu...")

    def work():
        s = genius.search_song(q)
        return (s.title, s.artist, s.lyrics) if s else None

    try:
        r = await run(work)
    except Exception as e:
        return await wait.edit(f"❌ Error: {e}")
    if not r:
        return await wait.edit("Lyrics nahi mile 😕")
    title, artist, text = r
    await wait.edit(f"🎤 {title} - {artist}")
    for i in range(0, len(text), 4000):
        await m.reply(text[i:i + 4000])


# ---------------------------------------------------------------- voice chat
async def is_admin(c, m):
    if m.from_user is None:  # anonymous admin
        return True
    try:
        mem = await c.get_chat_member(m.chat.id, m.from_user.id)
        return mem.status in (ChatMemberStatus.OWNER, ChatMemberStatus.ADMINISTRATOR)
    except Exception:
        return False


async def ensure_assistant(chat_id):
    try:
        await assistant.get_chat_member(chat_id, "me")
        return True
    except Exception:
        pass
    try:
        link = await bot.export_chat_invite_link(chat_id)
        await assistant.join_chat(link)
        return True
    except Exception as e:
        log.warning("assistant join failed: %s", e)
        return False


async def play_head(chat_id):
    info = await run(yt_stream, QUEUES[chat_id][0]["vid"])
    await call.play(
        chat_id,
        MediaStream(info["url"], AudioQuality.HIGH, video_flags=MediaStream.Flags.IGNORE),
    )


async def advance(chat_id):
    """Current song hatao, agla bajao. Agar kuch nahi bacha to VC chhod do."""
    q = QUEUES.get(chat_id, [])
    if q:
        q.pop(0)
    while q:
        try:
            await play_head(chat_id)
            return q[0]
        except Exception as e:
            log.warning("play failed, skipping: %s", e)
            q.pop(0)
    QUEUES.pop(chat_id, None)
    try:
        await call.leave_call(chat_id)
    except Exception:
        pass
    return None


@bot.on_message(filters.command(["play", "p"]) & filters.group)
async def play_cmd(c, m):
    if not call:
        return await m.reply("VC feature band hai (SESSION_STRING set nahi hai).")
    q = arg_of(m)
    if not q:
        return await m.reply("Aise likho: /play kesariya")
    if limited(uid_of(m)):
        return await m.reply("⏳ Thoda ruko...")
    wait = await m.reply("🔎 Dhundh raha hu...")
    kind, val = await resolve(q)
    if kind == "err":
        return await wait.edit(val)
    try:
        if kind == "id":
            t = await run(yt_stream, val)
            track = {"vid": val, "title": t["title"], "duration": t["duration"]}
        else:
            res = await run(yt_search, val, 1)
            if not res:
                return await wait.edit("Kuch nahi mila 😕")
            track = res[0]
    except Exception as e:
        log.exception("track lookup failed")
        return await wait.edit(f"❌ Error: {e}")
    track["by"] = m.from_user.first_name if m.from_user else "Admin"

    chat_id = m.chat.id
    if not await ensure_assistant(chat_id):
        return await wait.edit(
            "❌ Assistant account group me nahi hai. Bot ko admin banao (invite users permission) "
            "ya assistant ko group me add karo."
        )
    queue = QUEUES.setdefault(chat_id, [])
    queue.append(track)
    if len(queue) > 1:
        return await wait.edit(f"📝 Queue me #{len(queue) - 1}: {track['title']}")
    try:
        await play_head(chat_id)
    except Exception as e:
        QUEUES.pop(chat_id, None)
        log.exception("play failed")
        if "NoActiveGroupCall" in type(e).__name__:
            return await wait.edit("❌ Pehle group ka Voice Chat start karo, phir /play karo.")
        return await wait.edit(f"❌ VC error: {type(e).__name__}")
    await wait.edit(f"▶️ Baj raha hai: {track['title']} [{fmt(track['duration'])}]\n👤 {track['by']}")


if call:
    @call.on_update()
    async def on_update(_, update):
        if not isinstance(update, StreamEnded):
            return
        chat_id = update.chat_id
        nxt = await advance(chat_id)
        if nxt:
            await bot.send_message(chat_id, f"▶️ Ab baj raha hai: {nxt['title']}")
        else:
            await bot.send_message(chat_id, "✅ Queue khatam, VC chhod diya.")


@bot.on_message(filters.command("skip") & filters.group)
async def skip_cmd(c, m):
    if not call or not QUEUES.get(m.chat.id):
        return await m.reply("Kuch baj hi nahi raha.")
    if not await is_admin(c, m):
        return await m.reply("Sirf admin skip kar sakta hai.")
    nxt = await advance(m.chat.id)
    await m.reply(f"⏭ Ab baj raha hai: {nxt['title']}" if nxt else "⏹ Queue khatam, VC chhod diya.")


@bot.on_message(filters.command("pause") & filters.group)
async def pause_cmd(c, m):
    if not call or not QUEUES.get(m.chat.id):
        return await m.reply("Kuch baj hi nahi raha.")
    if not await is_admin(c, m):
        return await m.reply("Sirf admin kar sakta hai.")
    await call.pause(m.chat.id)
    await m.reply("⏸ Paused")


@bot.on_message(filters.command("resume") & filters.group)
async def resume_cmd(c, m):
    if not call or not QUEUES.get(m.chat.id):
        return await m.reply("Kuch baj hi nahi raha.")
    if not await is_admin(c, m):
        return await m.reply("Sirf admin kar sakta hai.")
    await call.resume(m.chat.id)
    await m.reply("▶️ Resumed")


@bot.on_message(filters.command(["end", "stop"]) & filters.group)
async def end_cmd(c, m):
    if not call or not QUEUES.get(m.chat.id):
        return await m.reply("Kuch baj hi nahi raha.")
    if not await is_admin(c, m):
        return await m.reply("Sirf admin kar sakta hai.")
    QUEUES.pop(m.chat.id, None)
    try:
        await call.leave_call(m.chat.id)
    except Exception:
        pass
    await m.reply("⏹ Band kar diya.")


@bot.on_message(filters.command("queue") & filters.group)
async def queue_cmd(c, m):
    q = QUEUES.get(m.chat.id)
    if not q:
        return await m.reply("Queue khali hai.")
    lines = [f"▶️ {q[0]['title']}"] + [f"{i}. {t['title']}" for i, t in enumerate(q[1:], 1)]
    await m.reply("📜 Queue:\n" + "\n".join(lines[:15]))


@bot.on_message(filters.command("np") & filters.group)
async def np_cmd(c, m):
    q = QUEUES.get(m.chat.id)
    if not q:
        return await m.reply("Kuch baj nahi raha.")
    await m.reply(f"🎧 {q[0]['title']} [{fmt(q[0]['duration'])}]\n👤 {q[0]['by']}")


# ---------------------------------------------------------------- render health server
async def start_web():
    async def health(_):
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/", health)
    runner = web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner, "0.0.0.0", int(os.getenv("PORT", "10000"))).start()


async def main():
    await start_web()
    await bot.start()
    await bot.set_bot_commands([
        BotCommand("song", "Song dhundho aur mp3 bhejo"),
        BotCommand("lyrics", "Song ke lyrics"),
        BotCommand("play", "Voice chat me song bajao"),
        BotCommand("queue", "Queue dekho"),
        BotCommand("np", "Abhi kya baj raha hai"),
        BotCommand("skip", "Next song (admin)"),
        BotCommand("pause", "Pause (admin)"),
        BotCommand("resume", "Resume (admin)"),
        BotCommand("end", "VC band karo (admin)"),
        BotCommand("help", "Saari commands"),
    ])
    if assistant:
        await assistant.start()
        await call.start()
    log.info("Bot chalu hai (VC: %s)", "on" if call else "off")
    await idle()


if __name__ == "__main__":
    asyncio.get_event_loop().run_until_complete(main())
