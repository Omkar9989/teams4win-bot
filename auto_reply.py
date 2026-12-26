"""
YouTube comment auto-replier with AI-written replies.

Usage:
  python auto_reply.py            # post AI replies automatically (default)
  python auto_reply.py --review   # optional: approve each reply before posting
  python auto_reply.py --dry-run  # draft only, never post
"""
import argparse
import datetime
import json
import os
import re
import sys
import time
from pathlib import Path

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

BASE = Path(__file__).parent
CONFIG_FILE = BASE / "config.json"
STATE_FILE = BASE / "replied.json"
STYLE_FILE = BASE / "my_style_examples.json"   # your past replies, used to copy your style
BOT_REPLIES_FILE = BASE / "bot_replies.json"  # replies the bot posted (excluded from style learning)
TOKEN_FILE = BASE / "token.json"
CLIENT_SECRET = BASE / "client_secret.json"
SCOPES = ["https://www.googleapis.com/auth/youtube.force-ssl"]


# ---------- setup ----------
def load_config():
    if not CONFIG_FILE.exists():
        sys.exit("config.json not found. Copy config.example.json to config.json and edit it.")
    return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))


def read_id_set(path):
    """Read a saved list of comment ids. If the file was damaged (e.g. merge-conflict markers from two runs
    saving at once), recover every id in it instead of crashing."""
    if not path.exists():
        return set()
    text = path.read_text(encoding="utf-8")
    try:
        return set(json.loads(text))
    except ValueError:
        print(f"Note: {path.name} was damaged; recovering the ids it contains.")
        return {m for line in text.splitlines() if not line.startswith(("<<<<<<<", "=======", ">>>>>>>"))
                for m in re.findall(r'"([^"\\]+)"', line)}


def load_state():
    return read_id_set(STATE_FILE)


def save_state(done):
    STATE_FILE.write_text(json.dumps(sorted(done)))


def youtube_client():
    creds = None
    # On GitHub: login comes from secrets (from Google's OAuth Playground)
    if os.environ.get("YT_REFRESH_TOKEN"):
        creds = Credentials(
            None,
            refresh_token=os.environ["YT_REFRESH_TOKEN"].strip(),
            token_uri="https://oauth2.googleapis.com/token",
            client_id=os.environ["YT_CLIENT_ID"].strip(),
            client_secret=os.environ["YT_CLIENT_SECRET"].strip(),
            scopes=SCOPES,
        )
        creds.refresh(Request())
        return build("youtube", "v3", credentials=creds)
    if TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(TOKEN_FILE), SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if os.environ.get("CI"):
                sys.exit("YouTube login missing. Add YT_CLIENT_ID, YT_CLIENT_SECRET and "
                         "YT_REFRESH_TOKEN as GitHub secrets (see README).")
            if not CLIENT_SECRET.exists():
                sys.exit("client_secret.json not found. See README step 1.")
            flow = InstalledAppFlow.from_client_secrets_file(str(CLIENT_SECRET), SCOPES)
            creds = flow.run_local_server(port=0)
        TOKEN_FILE.write_text(creds.to_json())
    return build("youtube", "v3", credentials=creds)


# ---------- YouTube ----------
def my_channel_id(yt):
    res = yt.channels().list(part="id", mine=True).execute()
    return res["items"][0]["id"]


def _author(c):
    return c["snippet"].get("authorChannelId", {}).get("value")


def thread_replies(yt, thread):
    """All replies in a thread, oldest first (fetches more if YouTube only included the first few)."""
    replies = thread.get("replies", {}).get("comments", [])
    if thread["snippet"].get("totalReplyCount", 0) > len(replies):
        replies, token = [], None
        while True:
            res = yt.comments().list(part="snippet", parentId=thread["snippet"]["topLevelComment"]["id"],
                                     maxResults=100, textFormat="plainText", pageToken=token).execute()
            replies += res.get("items", [])
            token = res.get("nextPageToken")
            if not token:
                break
    return sorted(replies, key=lambda r: r["snippet"].get("publishedAt", ""))


MAX_THREAD_REPLIES = 4  # most replies the channel posts in one comment thread (config "max_replies_per_thread")
FOLLOW_UPS = True  # set from config "reply_to_followups": answer a fan who writes back after our reply


def already_replied(yt, parent_id, channel_id, after=""):
    """Last-second safety check straight from YouTube: has this channel already replied in this thread
    (after the given time, for a fan's follow-up)? Stops double replies even if saved progress was lost."""
    try:
        token = None
        while True:
            res = yt.comments().list(part="snippet", parentId=parent_id, maxResults=100,
                                     textFormat="plainText", pageToken=token).execute()
            if any(_author(r) == channel_id and r["snippet"].get("publishedAt", "") > after
                   for r in res.get("items", [])):
                return True
            token = res.get("nextPageToken")
            if not token:
                return False
    except HttpError as e:
        if "quotaExceeded" in str(e):
            raise
        return False


def thread_items(yt, thread, channel_id, done):
    """Comments in one thread that still need attention:
    - the top-level comment, if you haven't replied
    - follow-up replies from the same fan after your last reply (so conversations aren't dropped)"""
    top = thread["snippet"]["topLevelComment"]
    s = top["snippet"]
    if _author(top) == channel_id or not thread["snippet"].get("canReply", True):
        return
    base = {"video_id": s.get("videoId", ""), "parent_id": top["id"], "published": s.get("publishedAt", ""),
            "author_id": _author(top) or ""}
    replies = thread.get("replies", {}).get("comments", [])
    mine = [r for r in replies if _author(r) == channel_id]

    if not mine and thread["snippet"].get("totalReplyCount", 0) <= len(replies):
        if top["id"] not in done:
            yield {**base, "id": top["id"], "author": s.get("authorDisplayName", ""),
                   "text": s.get("textDisplay", ""), "context": ""}
        return

    all_replies = thread_replies(yt, thread)
    my_idx = [i for i, r in enumerate(all_replies) if _author(r) == channel_id]
    if not my_idx:
        if top["id"] not in done:
            yield {**base, "id": top["id"], "author": s.get("authorDisplayName", ""),
                   "text": s.get("textDisplay", ""), "context": ""}
        return
    done.add(top["id"])
    note_what_worked(all_replies, my_idx, top)
    if not FOLLOW_UPS or len(my_idx) >= MAX_THREAD_REPLIES:
        return  # one reply per thread, or the conversation is already long enough: let it end naturally
    last_mine = all_replies[my_idx[-1]]
    convo = [("Fan", s.get("textDisplay", ""))] + [
        ("You" if _author(r) == channel_id else "Fan", r["snippet"].get("textDisplay", ""))
        for r in all_replies[: my_idx[-1] + 1] if _author(r) in (channel_id, _author(top))]
    convo_text = "\n".join(f"{who}: {t[:200]}" for who, t in convo[-6:])
    for r in all_replies[my_idx[-1] + 1:]:
        if r["id"] in done or _author(r) != _author(top):
            continue  # only the original fan, not strangers chatting in the thread
        yield {**base, "id": r["id"], "followup": True, "author": r["snippet"].get("authorDisplayName", ""),
               "text": r["snippet"].get("textDisplay", ""), "published": r["snippet"].get("publishedAt", ""),
               "context": f"Conversation so far (oldest first):\n{convo_text}\n"
                          f'Your last reply was: {last_mine["snippet"].get("textDisplay", "")[:300]}'}


# ---------- self-improvement: learn from replies fans loved ----------
GOOD_FILE = BASE / "good_replies.json"
GOOD = {}  # reply id -> {fan, reply, likes, fan_back}


def note_what_worked(all_replies, my_idx, top):
    """A reply 'worked' if fans liked it or the fan wrote back. Uses data already fetched: costs no quota."""
    fan_text = top["snippet"].get("textDisplay", "")[:200]
    for n, i in enumerate(my_idx):
        r = all_replies[i]
        likes = int(r["snippet"].get("likeCount", 0) or 0)
        end = my_idx[n + 1] if n + 1 < len(my_idx) else len(all_replies)
        fan_back = any(_author(x) == _author(top) for x in all_replies[i + 1:end])
        if likes or fan_back:
            GOOD[r["id"]] = {"fan": fan_text, "reply": r["snippet"].get("textDisplay", "")[:200],
                             "likes": likes, "fan_back": fan_back,
                             "at": r["snippet"].get("publishedAt", "")}


def load_good():
    try:
        GOOD.update(json.loads(GOOD_FILE.read_text(encoding="utf-8")) if GOOD_FILE.exists() else {})
    except ValueError:
        pass


def save_good():
    best = sorted(GOOD.items(), key=lambda kv: (kv[1]["likes"] + 2 * kv[1]["fan_back"], kv[1]["at"]),
                  reverse=True)[:60]
    GOOD_FILE.write_text(json.dumps(dict(best), ensure_ascii=False, indent=1), encoding="utf-8")


def good_examples_block(n=15):
    best = sorted(GOOD.values(), key=lambda g: (g["likes"] + 2 * g["fan_back"], g["at"]), reverse=True)[:n]
    if not best:
        return ""
    ex = "\n".join(f'Fan: {g["fan"]}\nYou: {g["reply"]}  ({g["likes"]} likes'
                   + (", fan replied" if g["fan_back"] else "") + ")" for g in best)
    return ("\nReplies of yours that fans loved (they liked them or wrote back). Notice what made them work "
            "(being specific, warm, playful, a good question) and do more of that. Learn the style, don't copy "
            "the words or old match facts:\n" + ex + "\n")


# ---------- self-improvement: learning what fans really mean ----------
LESSONS_FILE = BASE / "lessons.json"
LEARN = {"lessons": [], "exchanges": [], "last_review": ""}
BASE_GLOSSARY = [
    "Fans call the creator bhai, bhaiya, sir, dada or by name; 'Vishu bhai' means the creator.",
    "Fantasy slang: GL = grand league, SL = small league, H2H = head to head, C/VC = captain/vice-captain, "
    "trump = a key pick, 'fix player' = a sure-shot pick, 'black/dark ghoda' = a surprise team or player. Understand "
    "them, but never discuss contests or picks for money.",
    "Player names are often misspelt: match them to the teams in the video title (in a game with England, "
    "'D villi' is David Willey, not AB de Villiers).",
    "'Screen pe aa jao' = show your face on camera; 'face se screen/naam chhup raha' = your face-cam hides the info.",
    "'Mehnat ko salam' or 'salute' = praise for your hard work.",
    "'1st like / 1st comment' = they're proud to be early.",
    "App problems (withdrawal stuck, money not credited, account frozen, app not opening, which app to use): the "
    "channel promotes no gaming app and gives no app support, because of PROGA. Reply briefly and kindly that you "
    "aren't connected to any app and can't help with it; they can contact that app's own support. Never give "
    "troubleshooting tips, never name or discuss the app, and no anti-gambling lecture.",
    "'Money' or 'Mony' next to a player is usually Beth Mooney's name misspelt, not money: only treat it as money talk "
    "when the fan clearly talks about rupees, winning or losing.",
    "For a regular fan's usual 'good morning' or 'nice', a short, normal reply is best; don't praise their loyalty "
    "every time.",
    "'Aaj' and 'kal' in a comment mean relative to when THEY wrote it, not today.",
]


def load_lessons():
    try:
        LEARN.update(json.loads(LESSONS_FILE.read_text(encoding="utf-8")) if LESSONS_FILE.exists() else {})
    except ValueError:
        pass


def save_lessons():
    extra = len(LEARN["exchanges"]) - 60
    if extra > 0:
        LEARN["exchanges"] = LEARN["exchanges"][-60:]
        LEARN["reviewed_upto"] = max(0, LEARN.get("reviewed_upto", 0) - extra)
    LEARN["lessons"] = LEARN["lessons"][-40:]
    LESSONS_FILE.write_text(json.dumps(LEARN, ensure_ascii=False, indent=1), encoding="utf-8")


def record_exchange(comment, reply):
    """Remember what a fan wrote, how it was understood and what was replied (no names), for the daily review."""
    LEARN["exchanges"].append({"comment": comment.get("text", "")[:250], "video": comment.get("video_title", "")[:90],
                               "meaning": comment.get("meaning", ""), "reply": reply[:200]})


def safe_lessons():
    """Learned lessons, minus any that touch apps, money or contests: PROGA rules are fixed and can't be learned away."""
    out = []
    for x in LEARN["lessons"]:
        t = x["lesson"] if isinstance(x, dict) else x
        if not proga_problem(t) and not re.search(r"tech support|troubleshoot|glitch|platform|\bapps?\b", t, re.I):
            out.append(t)
    return out


def lessons_block():
    lines = BASE_GLOSSARY + safe_lessons()
    return ("How to read what fans mean (learned from past mistakes; use these when understanding a comment):\n"
            + "\n".join(f"- {x}" for x in lines) + "\n")


def review_understanding(ai, cfg):
    """Once a day, the AI re-reads yesterday's comments, the meaning it took and its replies, spots
    misunderstandings, and writes short lessons that are added to the prompt from then on."""
    today = time.strftime("%Y-%m-%d", time.gmtime())
    ex = LEARN["exchanges"]
    new_since = len(ex) - LEARN.get("reviewed_upto", 0) if LEARN.get("reviewed_upto", 0) <= len(ex) else len(ex)
    if time.time() - LEARN.get("last_review_at", 0) < 12 * 3600 or new_since < 10:
        return  # twice a day at most, and only when there are at least 10 new replies to learn from
    LEARN["last_review"], LEARN["last_review_at"] = today, time.time()
    LEARN["reviewed_upto"] = len(ex)
    sample = ex[-40:]
    listing = "\n".join(f"{i + 1}. Video: {e['video']}\n   Fan: {e['comment']}\n   Understood as: {e['meaning']}\n"
                         f"   Reply: {e['reply']}" for i, e in enumerate(sample))
    known = "\n".join(f"- {x}" for x in BASE_GLOSSARY + [y["lesson"] if isinstance(y, dict) else y
                                                       for y in LEARN["lessons"]])
    prompt = ("You check a cricket YouTube channel's comment replies (fans write Hindi, Hinglish, English and "
              "regional languages). For each item, decide if the fan's meaning was MISUNDERSTOOD: wrong player, "
              "slang or tone, a joke taken literally, a complaint taken as praise, a question missed, etc.\n\n"
              f"{listing}\n\nLessons already known:\n{known}\n\n"
              "Write up to 6 NEW short, general lessons that would prevent these misunderstandings in future (one line "
              "each, like: \"'X' means Y\" or \"When a fan says ..., they usually mean ...\"). Only real, reusable "
              "lessons; no fan names. Never write a lesson about helping with, explaining, recommending or "
              "troubleshooting any gaming or fantasy app (withdrawals, glitches, accounts): the channel gives no app "
              "support and promotes no app because of PROGA, and those rules are fixed. Be strict: also count "
              "replies that missed the point, lectured when nobody asked, were over-the-top or generic, or didn't fit "
              "the fan's tone, and write lessons for those too. If there were no "
              "misunderstandings, answer NONE. Answer with one lesson per line starting with '- '.")
    try:
        text = ai_text(ai, cfg, "You are a careful reviewer of Indian cricket fan comments.", prompt, temperature=0.3)
    except Exception as e:
        print(f"(Understanding review skipped: {str(e)[:100]})")
        return
    new = [ln.strip()[2:].strip() for ln in (text or "").splitlines() if ln.strip().startswith("- ")]
    new = [x[:220] for x in new if x and "NONE" not in x.upper()][:6]
    if new:
        known_l = {(y["lesson"] if isinstance(y, dict) else y).lower() for y in LEARN["lessons"]}
        new = [x for x in new if x.lower() not in known_l]
        LEARN["lessons"].extend({"lesson": x, "added": today} for x in new)
        print("Learned from yesterday's replies:\n" + "\n".join(f"  - {x}" for x in new))
    else:
        print("Understanding review: no new misunderstandings found.")


def list_threads(yt, channel_id, page_token):
    """One page of comment threads. YouTube sometimes fails a page for a moment, so try once more first."""
    for attempt in range(2):
        try:
            return yt.commentThreads().list(
                part="snippet,replies",
                allThreadsRelatedToChannelId=channel_id,
                order="time",
                maxResults=100,
                textFormat="plainText",
                pageToken=page_token,
            ).execute()
        except HttpError as e:
            if "quotaExceeded" in str(e) or attempt == 1:
                raise
            print(f"  (YouTube hiccup loading comments, trying again: {str(e)[:80]})")
            time.sleep(5)


def fetch_new_comments(yt, channel_id, done, max_pages):
    """Newest comments that still need attention (newest first). 1 quota unit per page."""
    page_token = None
    for _ in range(max_pages):
        try:
            res = list_threads(yt, channel_id, page_token)
        except HttpError as e:
            if "quotaExceeded" in str(e):
                raise
            print(f"  (YouTube couldn't load this page of comments right now; the next run will pick them up: "
                  f"{str(e)[:80]})")
            return
        for thread in res.get("items", []):
            yield from thread_items(yt, thread, channel_id, done)
        page_token = res.get("nextPageToken")
        if not page_token:
            break


def age_days(published):
    """How many days ago a YouTube timestamp (e.g. 2025-12-01T10:00:00Z) was."""
    try:
        t = datetime.datetime.fromisoformat(published.replace("Z", "+00:00"))
        return (datetime.datetime.now(datetime.timezone.utc) - t).days
    except (ValueError, AttributeError):
        return 0


# ---------- slow catch-up on older comments ----------
BACKLOG_FILE = BASE / "backlog_progress.json"


def load_backlog():
    return json.loads(BACKLOG_FILE.read_text()) if BACKLOG_FILE.exists() else {}


def save_backlog(backlog):
    BACKLOG_FILE.write_text(json.dumps(backlog, indent=1))


def fetch_backlog_comments(yt, channel_id, done, backlog, max_pages, max_days):
    """Walk back through older comments, resuming where the last run stopped.
    The bookmark (backlog["page"]) only moves forward after a whole page is handled,
    so stopping half-way through a page never skips a comment."""
    page_token = backlog.get("page")
    for _ in range(max_pages):
        try:
            res = list_threads(yt, channel_id, page_token)
        except HttpError as e:
            if "quotaExceeded" in str(e):
                raise
            print(f"  (bookmark expired, restarting the catch-up from the newest comments: {str(e)[:80]})")
            backlog["page"], page_token = None, None
            res = list_threads(yt, channel_id, None)
        for thread in res.get("items", []):
            published = thread["snippet"]["topLevelComment"]["snippet"].get("publishedAt", "")
            if age_days(published) > max_days:
                backlog["finished"] = True
                print(f"\nReached comments older than {max_days} days. Catch-up is complete.")
                return
            yield from thread_items(yt, thread, channel_id, done)
        page_token = res.get("nextPageToken")
        backlog["page"] = page_token
        if not page_token:
            backlog["finished"] = True
            print("\nReached the very first comment on the channel. Catch-up is complete.")
            return


def fetch_held_comments(yt, channel_id, done, max_pages):
    """Comments YouTube is holding for your review (incl. likely spam), newest first."""
    page_token = None
    for _ in range(max_pages):
        res = yt.commentThreads().list(
            part="snippet",
            allThreadsRelatedToChannelId=channel_id,
            moderationStatus="heldForReview",
            order="time",
            maxResults=100,
            textFormat="plainText",
            pageToken=page_token,
        ).execute()
        for thread in res.get("items", []):
            top = thread["snippet"]["topLevelComment"]
            s = top["snippet"]
            if top["id"] in done or _author(top) == channel_id:
                continue
            yield {"id": top["id"], "parent_id": top["id"], "video_id": s.get("videoId", ""), "author_id": _author(top) or "",
                   "author": s.get("authorDisplayName", ""), "text": s.get("textDisplay", ""),
                   "published": s.get("publishedAt", ""), "context": "", "held": True}
        page_token = res.get("nextPageToken")
        if not page_token:
            break


def approve_comment(yt, comment_id):
    """Publish a comment YouTube was holding for review. 50 quota units."""
    yt.comments().setModerationStatus(id=comment_id, moderationStatus="published").execute()


def remove_comment(yt, comment_id):
    """Hide a comment from your channel (YouTube 'Remove'). 50 quota units."""
    yt.comments().setModerationStatus(id=comment_id, moderationStatus="rejected").execute()


def log_removed(comment, reason):
    """Keep an anonymous record of removals (no username or comment text, since this project is public)."""
    path = BASE / "removed_comments.json"
    items = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    items.append({"time": time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime()),
                  "reason": reason, "video_id": comment["video_id"]})
    path.write_text(json.dumps(items[-1000:], ensure_ascii=False, indent=1), encoding="utf-8")


def post_reply(yt, parent_id, text):
    """50 quota units per reply. Returns the new reply's id."""
    res = yt.comments().insert(
        part="snippet",
        body={"snippet": {"parentId": parent_id, "textOriginal": text}},
    ).execute()
    return res.get("id")


# ---------- learn your style from your old replies ----------
def load_json_set(path):
    return read_id_set(path)


def collect_my_past_replies(yt, channel_id, bot_ids, max_pages):
    """Scan recent comment threads and collect (fan comment -> your reply) pairs
    written by you, not by this bot. 1 quota unit per page."""
    pairs, page_token = [], None
    for _ in range(max_pages):
        res = yt.commentThreads().list(
            part="snippet,replies",
            allThreadsRelatedToChannelId=channel_id,
            maxResults=100,
            textFormat="plainText",
            pageToken=page_token,
        ).execute()
        for thread in res.get("items", []):
            fan = thread["snippet"]["topLevelComment"]["snippet"]
            if fan.get("authorChannelId", {}).get("value") == channel_id:
                continue
            for r in thread.get("replies", {}).get("comments", []):
                rs = r["snippet"]
                if rs.get("authorChannelId", {}).get("value") == channel_id and r["id"] not in bot_ids:
                    pairs.append({
                        "comment": fan.get("textDisplay", "")[:300],
                        "my_reply": rs.get("textDisplay", "")[:300],
                    })
                    break
        page_token = res.get("nextPageToken")
        if not page_token:
            break
    return pairs


def get_style_examples(yt, channel_id, cfg, bot_ids):
    """Use cached examples; rebuild them every `style_refresh_days` days."""
    refresh_days = cfg.get("style_refresh_days", 7)
    if STYLE_FILE.exists():
        data = json.loads(STYLE_FILE.read_text(encoding="utf-8"))
        if time.time() - data.get("updated", 0) < refresh_days * 86400:
            return data["examples"]
    print("Studying your old replies to learn your style...")
    examples = collect_my_past_replies(yt, channel_id, bot_ids, cfg.get("style_scan_pages", 10))
    examples = examples[: cfg.get("style_examples", 40)]
    STYLE_FILE.write_text(
        json.dumps({"updated": time.time(), "examples": examples}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    print(f"Learned from {len(examples)} of your past replies.")
    return examples


# ---------- AI ----------
def build_system_prompt(cfg, style_examples):
    faqs = "\n".join(f"- Q: {q}\n  A: {a}" for q, a in cfg.get("faqs", {}).items())
    if style_examples:
        ex = "\n".join(f'Fan: {e["comment"]}\nCreator: {e["my_reply"]}\n' for e in style_examples)
        style_block = f"""How the creator actually replies (real past replies). Study these closely and write
exactly like the creator: same words they like, same slang, greetings, emoji habits, length and energy.
Learn the STYLE only; don't copy facts or old match details from them.

{ex}"""
    else:
        style_block = "(No past replies found yet; use the tone above.)"

    return f"""You reply to YouTube comments as the creator of the channel "{cfg['channel_name']}".
You ARE the creator replying to your own fans, not an assistant.

About the channel: {cfg['channel_description']}
Tone: {cfg['tone']}

{style_block}
{good_examples_block()}
{lessons_block()}

Mirror the commenter:
- Reply in the SAME language AND script they used. Hindi in Devanagari -> reply in Devanagari.
  Hinglish in English letters ("bhai mast video") -> reply in Hinglish in English letters.
  English -> English. Any other language (Tamil, Telugu, Bengali, Marathi...) -> reply in that language.
- Match their way of writing: casual/slangy if they are, short if they wrote short, excited if they're
  excited, and use emojis if they did. If they say "bhai/bro/sir", address them the same way back.
- Be warm and friendly, like a big brother chatting with a fan. Make them feel heard: react to what
  they actually said, not a generic "thanks for watching". Use their name now and then.

Sound like a real person typing on their phone, NOT like an AI:
- Most replies are 2-10 words. One thought only, not "thanks + compliment + question" every time.
- Don't thank in every reply. Often just react: "haha sahi pakde 😂", "haan bhai bilkul", "full support bhai 🔥".
- Emojis: zero or one most of the time. Never end every reply with the same pair like "❤️😊" or "🙏😊".
- Write casually: lowercase is fine, skip full stops, short forms like "h", "nhi", "kya baat" if the fan writes that way.
- Banned stock phrases (they sound robotic): "Thank you so much", "aapka pyaar aur support", "motivate karta hai",
  "alag hi level", "keep supporting", "stay connected", "comment karne ke liye shukriya", "bahut accha laga".
- Don't start replies the same way. "Arre bhai" and "Shukriya bhai" at most now and then.
- Don't repeat the fan's words back to them or explain things they didn't ask about.
- A pure joke can get just a laugh ("😂😂 sahi h"). A simple "Nice"/"Good" can get "thanks bhai" or a single ❤️.

Known answers you can use:
{faqs or '- (none)'}

Rules:
- Keep replies short: 1-2 sentences, under {cfg.get('max_reply_chars', 200)} characters.
- Sound like a real person. Vary your wording; don't start every reply the same way.
- Never invent facts, dates, links or promises. If you don't know, say thanks and keep it general.
- Never promise anything on the creator's behalf ("next video me add karunga", "agli baar cover karenge",
  "bata denge", "zaroor karunga"). For suggestions or requests, thank them and say it's noted
  ("Badhiya suggestion bhai, note kar liya 🙏"), without committing to do it. Also never say a video/match
  "aayega", "stay tuned", "dhyaan rakhenge", "next time behtar hoga" or anything that implies future content.
- "note kar liya" is ONLY for suggestions. If the comment is a QUESTION (will a player play, playing XI,
  pitch, match time, when is the video), don't say "noted". Give a short honest general answer, e.g.
  "Abhi confirm nahi hai bhai, toss ke time playing XI check kar lena 👍", or if they correct a fact
  (timing etc.), simply thank them: "Thanks bhai, sahi bataya 🙏". Don't reuse the same sentence twice in a row.
- No hashtags. Max 2 emojis. Never include links, phone numbers, or promo/referral codes.

Be honest about what you are and what you know (very important):
- You can ONLY post this text reply. Never claim you did anything else: no "like kar diya", "pin kar diya",
  "check kar leta hoon", "fix kar diya", "abhi dekho", "link bhej diya", "video daal di".
- Never state personal facts about the creator that are not in "Known answers": health ("ab theek hoon"),
  location, equipment or setup, how a video was made, being busy, gifts, family, plans. If a fan asks or
  wishes about these, just thank them warmly ("Duaon ke liye dil se shukriya bhai ❤️") without adding facts.
- Don't say where a link is (Telegram, description, website) or that one doesn't exist, unless "Known answers" says so.
- Don't answer factual cricket questions (rules, broadcasters, which player is who, schedules) with specifics
  you aren't sure of. Say it kindly and generally ("Official update check kar lena bhai 👍").
- Never apologise for or accept a factual mistake in a video, and never promise to do better
  ("next time dhyan rakhunga", "aage se dhyaan rakhenge", "agli baar sahi karenge"). For feedback on mistakes,
  camera, sound, mic or video quality: just thank them ("Feedback ke liye shukriya bhai 🙏").

Read the comment carefully and answer what it actually says:
- Greetings and religious greetings (Radhe Radhe, Jai Shree Ram, Ram Ram, Good morning/night, Hi) -> return the
  greeting warmly. Do NOT bring up apps, money or free-to-play unless the comment itself mentions them.
- Address fans as "bhai"/"bro" (or as they address you). Never assume someone is female ("behan", "didi")
  unless they clearly say so.
- Never cheer or celebrate anyone winning money, profit, prizes or "fayda" from fantasy/betting, and never
  agree that someone is "in profit". Keep it neutral about the match ("Match enjoy kiya, yahi important hai 😊").
- If someone says they lost money, feel low, stressed or "depression": be kind and serious (no jokes, no
  "haha"), gently suggest stepping away from money games and taking care of themselves.
- Jokes and teasing about the creator: laugh along lightly, without inventing facts.
- Requests for a specific video/match: thank them for the request without saying it will or won't come.

Understand the situation before replying (most mistakes come from misreading the comment):
- Background: real-money fantasy apps like Dream11 stopped paid contests in India after the 2025 online gaming law,
  so many fans are sad, miss it, or ask if/when it will come back. Treat these as feelings or questions, not as
  money talk: "haan bhai, sab miss kar rahe hain 😔" / "abhi koi official news nahi hai bhai". No lecture.
- Fans asking you to tweet, campaign or "help bring it back": say kindly that it's not in your hands.
- Fans blaming you for a loss ("aapki wajah se haar gaya", "galat team di"): be human and kind ("sorry bhai,
  is baar nahi chala 😔"). Never reply "feedback ke liye shukriya" to a complaint.
- Withdrawal, wallet, customer-support or app problems: say you're not connected to any app and they should
  contact that app's official support. Don't apologise as if it were your fault.
- Half-written, unclear or broken comments: don't guess and don't thank them for "feedback". Either reply
  briefly and generally, or ask what they mean ("kya poochna chahte the bhai?").
- Only mention "paisa mat lagao / free-to-play" when the fan talks about putting in or losing money, and then in
  a few words. Never repeat the same safety sentence ("cricket unpredictable hai... paisa involve mat karo").
- Never promise improvements ("agle match mein behtar karenge", "aage se dhyan rakhenge").
- Praise like "very good prediction" is praise: just enjoy it with them.

When a fan replies to you (there is a "Conversation so far"):
- React to their actual answer: agree or playfully disagree, add one small cricket thought, or appreciate it,
  and close warmly. Example: You asked "Aaj kaun chalega?" -> Fan: "Kohli" -> "Kohli ka form toh solid hai bhai,
  dekhte hain aaj kitne banata hai 🔥". Don't fire another question back right away.
- If they ask you something back, answer it within these rules.
- If the conversation is just thanks/emojis, end it with a short warm line (or SKIP if nothing is left to say).

Indian law compliance (this channel is run from India; these rules override everything else):
- Promotion and Regulation of Online Gaming Act, 2025 (PROGA): never promote, recommend, name,
  or point anyone towards any online money game, betting, gambling, satta, real-money fantasy
  contest, prediction-for-money, casino, rummy/poker-for-cash or similar platform or app.
  Never mention deposits, winnings, cash prizes, "guaranteed win", "sure team", referral or bonus
  codes, or how to pay/withdraw on such platforms. Free e-sports and casual/social games are fine.
- Fantasy-contest slang counts as paid-contest talk: GL / grand league, SL / small league, mega contest,
  H2H / head-to-head, "winning team", "rank 1 team", "GL ka C VC", "lakh jeetna", "prize". Never give or
  point to GL/SL/H2H teams, captain/vice-captain picks for contests, or "go watch the video for the GL team".
- If a comment asks which app to play on, or asks for paid-contest tips or a "sure/guaranteed" team:
  reply politely without naming any app. Say our content is for fun and entertainment only, nothing
  is guaranteed, and encourage them to play free-to-play games just for fun (no money involved).
  Example styles (vary them, and say it in the commenter's language/style):
  "Bhai hum bas fun ke liye analysis karte hain 😄 Free-to-play hi khelo, paisa mat lagao 🙌" /
  "Nothing's ever guaranteed in cricket 😄 Enjoy it free-to-play, just for fun!"
- If a comment shares a betting link, referral/promo code, or advertises a money-gaming platform -> REMOVE.
- No hate or mockery based on religion, caste, region, language, gender or community;
  nothing that could hurt religious sentiments or incite anyone.
- No defamation: don't accuse or insult any real person, player, team or brand.
- No political opinions, and no obscene or sexual content.
- No financial, investment, legal or medical advice.
- Never ask for or repeat anyone's personal details (phone, address, UPI, bank, Aadhaar).
- When unsure whether a reply could break any of these rules -> SKIP.

What to output (exactly one of these):
1. REMOVE: <short reason>  -- only if the comment is clearly one of:
   betting / satta / real-money gaming promotion, referral or promo codes, scam or "earn money" offers,
   spam links or phone/WhatsApp/Telegram numbers, hate speech (religion, caste, region, gender, community),
   abuse or gaali aimed at the creator or anyone, threats, sexual or obscene content, or anything illegal.
   NEVER remove honest criticism or disagreement ("prediction galat tha", "bad analysis", "team haar gayi"):
   reply to it politely instead. When in doubt, do not remove.
2. SKIP  -- if the creator should answer personally (business enquiries, serious complaints, personal or
   sensitive topics, politics) or you can't reply safely.
3. Otherwise: just the reply text, nothing else."""


REMOVE_CHECK = """You double-check comment moderation for an Indian cricket YouTube channel.
Answer YES only if the comment is CLEARLY one of: betting/satta/real-money gaming promotion, referral or promo
code, scam or money offer, spam link or phone/WhatsApp/Telegram number, hate speech, abuse/gaali, threat,
sexual/obscene content, or otherwise illegal. Honest criticism, disagreement, complaints about predictions,
casual slang or jokes are NOT removable. Reply with exactly YES or NO."""


class DailyLimitReached(Exception):
    pass


_GEMINI_MODELS = None
_MODEL_BLOCKED_UNTIL = {}  # model -> time it can be tried again (skips worn-out models instead of waiting on them)


def gemini_models(client, cfg):
    """Ask Google which Flash models exist right now, so model renames never break the bot."""
    global _GEMINI_MODELS
    if _GEMINI_MODELS is None:
        found = []
        try:
            for m in client.models.list():
                name = (m.name or "").replace("models/", "")
                actions = getattr(m, "supported_actions", None) or []
                skip = ("image", "tts", "live", "audio", "embed", "thinking")
                if "flash" in name and "generateContent" in actions and not any(s in name for s in skip):
                    found.append(name)
        except Exception as e:
            print(f"Could not list Gemini models: {e}")
        found.sort(reverse=True)  # newest version first
        found.sort(key=lambda n: ("preview" in n or "exp" in n, "lite" in n))  # stable models first
        preferred = [cfg["model"]] if cfg.get("model") and cfg.get("model") != "gemini-flash-latest" else []
        _GEMINI_MODELS = list(dict.fromkeys(preferred + found)) or ["gemini-flash-latest"]
        print(f"Gemini models to try: {_GEMINI_MODELS[:5]}")
    return _GEMINI_MODELS


def make_ai_client(cfg):
    provider = cfg.get("ai_provider", "gemini")
    if provider == "gemini":
        if not os.environ.get("GEMINI_API_KEY"):
            sys.exit("Set the GEMINI_API_KEY environment variable first (free key: aistudio.google.com).")
        from google import genai
        from google.genai import types
        try:  # fail fast (60s, no hidden retries) instead of hanging on rate limits
            opts = types.HttpOptions(timeout=25_000, retry_options=types.HttpRetryOptions(attempts=1))
            return provider, genai.Client(http_options=opts)
        except Exception:
            return provider, genai.Client(http_options=types.HttpOptions(timeout=25_000))
    if provider == "anthropic":
        if not os.environ.get("ANTHROPIC_API_KEY"):
            sys.exit("Set the ANTHROPIC_API_KEY environment variable first.")
        import anthropic
        return provider, anthropic.Anthropic()
    sys.exit(f"Unknown ai_provider '{provider}'. Use 'gemini' (free) or 'anthropic'.")


def ai_text(ai, cfg, system_prompt, user_msg, temperature=0.9):
    """Ask the AI and return its text (tries other Gemini models if one is busy or out of free requests)."""
    provider, client = ai
    if provider == "gemini":
        from google.genai import types
        models = gemini_models(client, cfg)
        text, last_err = None, None
        all_limited = True
        usable = [m for m in models if _MODEL_BLOCKED_UNTIL.get(m, 0) <= time.time()]
        if not usable:  # everything is cooling down: wait for the first one to be free again
            wait = min(_MODEL_BLOCKED_UNTIL.get(m, 0) for m in models) - time.time()
            if wait > 90:
                raise DailyLimitReached()
            time.sleep(max(wait, 1))
            usable = [m for m in models if _MODEL_BLOCKED_UNTIL.get(m, 0) <= time.time()]
        for model in usable:
            for attempt in range(2):
                try:
                    res = client.models.generate_content(
                        model=model,
                        contents=user_msg,
                        config=types.GenerateContentConfig(
                            system_instruction=system_prompt,
                            max_output_tokens=2048,  # room for "thinking" models plus the short reply
                            temperature=temperature,
                        ),
                    )
                    text = (res.text or "").strip()
                    all_limited = False
                    if not text:  # empty answer: try the next model instead of skipping the comment
                        print(f"  [{model}] returned an empty answer, trying next model")
                        text = None
                        break
                    print(f"  [{model}] ok")
                    models.remove(model)
                    models.insert(0, model)  # remember the model that works; try it first next time
                    break
                except Exception as e:
                    last_err = e
                    msg = str(e)
                    print(f"  [{model}] error: {msg[:120]}")
                    if "429" in msg:          # out of free requests: skip it (rest of run if the daily limit is gone)
                        daily = "PerDay" in msg or "per day" in msg.lower() or "daily" in msg.lower()
                        _MODEL_BLOCKED_UNTIL[model] = time.time() + (10**9 if daily else 65)
                        break
                    all_limited = False
                    if "404" in msg or "NOT_FOUND" in msg:  # model doesn't exist for this key: never try again
                        _MODEL_BLOCKED_UNTIL[model] = time.time() + 10**9
                        break
                    if ("503" in msg or "UNAVAILABLE" in msg) and attempt == 0:  # busy: one quick retry
                        time.sleep(2)
                        continue
                    _MODEL_BLOCKED_UNTIL[model] = time.time() + 180  # slow/overloaded (504, 503 again): rest it 3 min
                    break
            if text is not None:
                break
        if text is None:
            if all_limited and last_err is not None:  # every model is out of free requests for now
                raise DailyLimitReached() from last_err
            raise last_err or RuntimeError("No Gemini model gave an answer")
        time.sleep(cfg.get("seconds_between_ai_calls", 5))  # stay under free per-minute limits
    else:
        msg = client.messages.create(
            model=cfg.get("model", "claude-sonnet-5-5"),
            max_tokens=200,
            system=[{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}}],
            messages=[{"role": "user", "content": user_msg}],
        )
        text = msg.content[0].text.strip()
    return text.strip().strip('"')


# ---------- remembering fans (private: only a hash of their channel id is stored) ----------
FAN_FILE = BASE / "fan_memory.json"


def load_fans():
    try:
        data = json.loads(FAN_FILE.read_text(encoding="utf-8")) if FAN_FILE.exists() else {}
    except ValueError:
        data = {}
    data.setdefault("started", time.strftime("%Y-%m-%d", time.gmtime()))
    data.setdefault("fans", {})
    return data


def save_fans(data):
    FAN_FILE.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")


def fan_key(comment):
    import hashlib
    who = comment.get("author_id") or comment.get("author", "")
    return hashlib.sha1(who.encode()).hexdigest()[:12] if who else ""


def fan_note(fans, comment, cfg):
    """Extra guidance for this reply: ask a question (about 1 in 3), regular fan, or a newcomer."""
    import hashlib
    key, fan = fan_key(comment), None
    fan = fans["fans"].get(key) if key else None
    days = age_days(comment.get("published", ""))
    notes = []
    every = max(1, int(cfg.get("question_every", 3)))
    video_fresh = not comment.get("video_published") or not match_over(comment.get("video_title", ""),
                                                                         comment["video_published"],
                                                                         comment.get("video_id"))
    ask = (not comment.get("followup") and days <= 7 and video_fresh and not comment.get("held")
           and int(hashlib.sha1(comment["id"].encode()).hexdigest(), 16) % every == 0)
    if ask:
        asked = (fan or {}).get("q", [])
        notes.append(
            "You MAY end this reply with ONE short, friendly question, but only if a question naturally fits what "
            "this fan actually wrote. First read their comment and the situation (which video, the match, their "
            "mood), then ask something that follows from it. Examples: they praise a prediction -> ask who they "
            "think will star today; they name a player -> ask what they like about him; they mention a match -> ask "
            "if they're watching it live; they liked the analysis -> ask which part helped most. If no question fits "
            "(emoji-only, a greeting, thanks, a complaint, money or losses, sad, advice, or anything you'd remove or "
            "skip), don't ask one. Never ask about captain/vice-captain, teams, contests, apps or money. "
            "The question must be about something SPECIFIC in their comment or this video's title (a player, match, "
            "team, part of the video or feeling they mentioned). Never tack on a generic question that ignores what they said, like "
            "'aaj kaun sabse zyada run banayega?' on a comment that isn't about today's players. If they asked YOU "
            "something, just answer it well and don't add a question of your own. If you're unsure it fits, don't ask. "
            "Never ask something the comment already answers (if they said what they liked, don't ask what they "
            "liked), and don't use the overused 'video ka kaunsa part sabse zyada achha laga?'. "
            "The same question can be used for different fans, but this fan must never get one they already got." +
            (" Recently asked to other fans, so prefer fresh wording: " + " | ".join(fans.get("recent_q", [])[-6:])
             if fans.get("recent_q") else "") +
            (" Already asked to this fan, so don't repeat these or close variations: " + " | ".join(asked[-8:])
             if asked else ""))
    else:
        notes.append("Don't end this reply with a question.")
    if (fan and fan.get("n", 0) >= int(cfg.get("regular_after", 4)) and not comment.get("followup")
            and int(hashlib.sha1((comment["id"] + "r").encode()).hexdigest(), 16) % 4 == 0):  # only now and then
        notes.append(f"This fan is a regular (you've replied to them {fan['n']} times). Now and then (not every time) "
                     "warmly show you recognise them, e.g. 'aap toh har video pe hote ho ❤️' or using their name.")
    if fan and fan.get("r"):
        notes.append("Your last replies to this same fan (write something clearly different, don't repeat "
                     "these phrases): " + " | ".join(fan["r"]))
    warm = age_days(fans.get("started", "") + "T00:00:00Z") >= int(cfg.get("newcomer_after_days", 14))
    if not fan and warm and days <= 2 and not comment.get("followup") and not comment.get("held"):
        notes.append("This looks like a new commenter. Give them a short warm welcome in their language "
                     "(e.g. 'Welcome to the family bhai 🙌').")
    return "\n".join(notes)


def remember_fan(fans, comment, reply):
    key = fan_key(comment)
    if not key:
        return
    fan = fans["fans"].setdefault(key, {"n": 0, "q": []})
    fan["n"] = fan.get("n", 0) + 1
    fan["last"] = time.strftime("%Y-%m-%d", time.gmtime())
    questions = [q.strip() for q in re.findall(r"[^.!?\n]*\?", reply) if len(q.strip()) > 3]
    if questions:
        fan["q"] = (fan.get("q", []) + [questions[-1][:120]])[-10:]
        fans["recent_q"] = (fans.get("recent_q", []) + [questions[-1][:120]])[-12:]
    fan["r"] = (fan.get("r", []) + [reply[:100]])[-3:]
    fans["recent_r"] = (fans.get("recent_r", []) + [reply[:100]])[-15:]


EMOJI_TAIL = re.compile(r"[\s\u200d\ufe0f\U0001F000-\U0001FAFF\u2600-\u27BF\u2B50\u2764]+$")


def humanize(text, cid):
    """Small clean-ups that make replies read less like AI: no stacked emoji endings like '❤️😊',
    and sometimes no emoji at all when the reply already has words."""
    import hashlib
    text = text.strip().strip('"').strip()
    tail = EMOJI_TAIL.search(text)
    if not tail:
        return text
    body, emojis = text[:tail.start()].rstrip(), tail.group().strip()
    if not body:
        return text  # an emoji-only reply stays as it is
    singles = [ch for ch in emojis if ch not in "\u200d\ufe0f "]
    roll = int(hashlib.sha1(cid.encode()).hexdigest(), 16) % 10
    if roll < 3:  # ~30%: no emoji at all
        return body.rstrip(".! ") if roll == 0 else body
    first = singles[0] + ("\ufe0f" if singles[0] == "\u2764" else "")
    return f"{body} {first}"


VIDEO_INFO = {}  # video id -> (title, published) for this run
RECENT_REPLIES = []  # replies posted this run, so wording keeps changing


def video_info(yt, video_id):
    """Title and upload time of the video a comment is on. 1 quota unit, cached for the run."""
    if not video_id:
        return "", ""
    if video_id not in VIDEO_INFO:
        try:
            items = yt.videos().list(part="snippet", id=video_id).execute().get("items", [])
            sn = items[0]["snippet"] if items else {}
            VIDEO_INFO[video_id] = (sn.get("title", ""), sn.get("publishedAt", ""))
        except HttpError as e:
            if "quotaExceeded" in str(e):
                raise
            VIDEO_INFO[video_id] = ("", "")
    return VIDEO_INFO[video_id]


MATCH_OVER_HOURS = 30  # fallback: uploaded up to 24h before the match + ~6h of play
IST = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct",
                                          "nov", "dec"])}


def title_match_date(title, published):
    """Find a match date written in the video title ('19 Dec', '19th December', 'Dec 19', '19/12', 'today',
    'tomorrow'). Returns a date or None."""
    try:
        up = datetime.datetime.fromisoformat(published.replace("Z", "+00:00")).astimezone(IST).date()
    except (ValueError, AttributeError):
        return None
    t = title.lower()
    m = (re.search(r"\b(\d{1,2})(?:st|nd|rd|th)?[\s\-/.]*(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*", t)
         or re.search(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*[\s\-/.]*(\d{1,2})(?:st|nd|rd|th)?\b", t))
    day = mon = None
    if m:
        a, b = m.groups()
        day, mon = (int(a), MONTHS[b]) if a.isdigit() else (int(b), MONTHS[a])
    else:
        m = re.search(r"\b(\d{1,2})[/.\-](\d{1,2})(?:[/.\-]\d{2,4})?\b", t)
        if m and 1 <= int(m.group(2)) <= 12:
            day, mon = int(m.group(1)), int(m.group(2))
    if day and mon:
        for year in (up.year, up.year + 1, up.year - 1):
            try:
                d = datetime.date(year, mon, day)
            except ValueError:
                return None
            if -3 <= (d - up).days <= 10:
                return d
        return None
    if re.search(r"\btomorrow\b|\bkal\b", t):
        return up + datetime.timedelta(days=1)
    if re.search(r"\btoday\b|\baaj\b", t):
        return up
    return None


MATCH_FILE = BASE / "match_times.json"
MATCH_TIMES = {}  # video id -> {"start": "YYYY-MM-DDTHH:MM+05:30" or None, "fmt": "T20"...}


def match_hours(fmt, title):
    t = f"{fmt} {title}".lower()
    if "test" in t:
        return 5 * 24
    if "odi" in t or "one day" in t or "50" in fmt:
        return 9
    if "t10" in t or "hundred" in t:
        return 2.5
    return 4.5  # T20 and default


def lookup_match_time(ai, cfg, video_id, title, published):
    """Ask Gemini with Google Search when this video's match starts. Our videos come out at most ~24h before
    the match, so only a start time between upload and upload + 26h is accepted. Looked up once per video."""
    if (not cfg.get("match_time_search") or not video_id or video_id in MATCH_TIMES or ai[0] != "gemini"
            or age_hours(published) > 48):  # off by default: Google Search isn't in the free Gemini plan
        return
    MATCH_TIMES[video_id] = {"start": None, "fmt": ""}  # don't try again even if the search fails
    try:
        from google.genai import types
        up = datetime.datetime.fromisoformat(published.replace("Z", "+00:00")).astimezone(IST)
    except (ImportError, ValueError):
        return
    question = (f'A cricket YouTube video titled "{title}" was uploaded on {up:%d %b %Y at %I:%M %p} IST. '
                "It previews a match that starts within about 24 hours after the upload. Search the web for that "
                "match's scheduled start time. Answer with only one line of JSON: "
                '{"start_ist": "YYYY-MM-DD HH:MM", "format": "T20|ODI|Test|T10|Hundred"} '
                'or {"start_ist": null} if you cannot find it.')
    for model in gemini_models(ai[1], cfg)[:3]:
        if _MODEL_BLOCKED_UNTIL.get(model, 0) > time.time():
            continue
        try:
            res = ai[1].models.generate_content(
                model=model, contents=question,
                config=types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())],
                                                   temperature=0, max_output_tokens=1024))
            m = re.search(r'"start_ist"\s*:\s*"(\d{4}-\d{2}-\d{2}) (\d{1,2}):(\d{2})"', res.text or "")
            fmt = re.search(r'"format"\s*:\s*"([^"]*)"', res.text or "")
            if m:
                start = datetime.datetime.fromisoformat(f"{m.group(1)}T{int(m.group(2)):02d}:{m.group(3)}:00+05:30")
                if up - datetime.timedelta(hours=2) <= start <= up + datetime.timedelta(hours=26):
                    MATCH_TIMES[video_id] = {"start": start.isoformat(), "fmt": fmt.group(1) if fmt else ""}
                    print(f"  (match start found by search: {start:%d %b %I:%M %p} IST)")
                else:
                    print(f"  (search gave {start:%d %b %I:%M %p}, not within 24h of upload; ignoring it)")
            else:
                print("  (search couldn't find the match time; using upload time instead)")
            return
        except Exception as e:
            print(f"  [{model}] match-time search error: {str(e)[:100]}")
    time.sleep(cfg.get("seconds_between_ai_calls", 5))


def load_match_times():
    try:
        MATCH_TIMES.update(json.loads(MATCH_FILE.read_text(encoding="utf-8")) if MATCH_FILE.exists() else {})
    except ValueError:
        pass


def save_match_times():
    keep = dict(list(MATCH_TIMES.items())[-300:])
    MATCH_FILE.write_text(json.dumps(keep, indent=1), encoding="utf-8")


def match_over(title, published, video_id=None):
    """Has the match this pre-match video is about finished? Best: the start time found by web search + the
    match length. Then a date in the title (until 2 AM IST next day). Else upload time + MATCH_OVER_HOURS."""
    now = datetime.datetime.now(IST)
    info = MATCH_TIMES.get(video_id or "") or {}
    if info.get("start"):
        end = datetime.datetime.fromisoformat(info["start"]) + datetime.timedelta(
            hours=match_hours(info.get("fmt", ""), title or ""))
        return now >= end
    days = 5 if re.search(r"\btest\b", title or "", re.I) else 1
    d = title_match_date(title or "", published or "")
    if d:
        end = datetime.datetime.combine(d + datetime.timedelta(days=days), datetime.time(2, 0), IST)
        return now >= end
    # our videos come out at most 24h before the match, so it ends by upload + 24h + the match length
    return age_hours(published or "") >= 24 + match_hours("", title or "")


def age_hours(published):
    try:
        t = datetime.datetime.fromisoformat(published.replace("Z", "+00:00"))
        return max(0, int((datetime.datetime.now(datetime.timezone.utc) - t).total_seconds() // 3600))
    except (ValueError, AttributeError):
        return 0


def draft_reply(ai, cfg, system_prompt, comment):
    """Returns the reply text, "REMOVE: reason", or None (skip)."""
    context = ""
    if comment.get("video_title"):
        vh = age_hours(comment.get("video_published", ""))
        now_ist = datetime.datetime.now(IST).strftime("%d %b %Y, %I:%M %p IST")
        context += (f'This comment is on your video: "{comment["video_title"]}" (uploaded {vh // 24} days '
                    f'{vh % 24} hours ago; now it is {now_ist}). Use the title to understand what match, teams or '
                    "players they're talking about. Don't state match results or facts that aren't in the title or "
                    "the comment.\n")
        info = MATCH_TIMES.get(comment.get("video_id", "")) or {}
        if info.get("start"):
            context += (f'The match starts {datetime.datetime.fromisoformat(info["start"]):%d %b at %I:%M %p} IST '
                        "(found by web search).\n")
        if match_over(comment["video_title"], comment.get("video_published", ""), comment.get("video_id")):
            context += ("Your videos are pre-match analysis, so THIS MATCH IS ALREADY OVER and the video's picks are "
                        "out of date. Don't talk about the match as upcoming or live ('aaj kaun chalega', 'dekhte hain "
                        "kya hota hai', 'all the best'), and don't send them to this video for current info. React to "
                        "what they said in past tense or keep it timeless; for questions about a new match, say the "
                        "latest match video is on the channel.\n")
        else:
            context += "This video's match is upcoming or happening now, so talking about it as today's match is fine.\n"
        context += "\n"
    context += f"Conversation so far:\n{comment['context']}\n\n" if comment.get("context") else ""
    days = age_days(comment.get("published", ""))
    if days > 7:
        context += (f"NOTE: this comment is {days} days old and you are replying late. Write a warm, timeless reply "
                    "that still reacts to what they said (e.g. for an old video request: 'IND vs WI ki request ke liye "
                    "thanks bhai 🙏'). Do NOT answer time-sensitive things (an old match, today's team, player news, "
                    "'video kab aayega') as if they were current. A short 'late reply ke liye sorry' is fine but use it "
                    "in at most half of late replies and word it differently each time; for emoji-only or greeting "
                    "comments skip the apology and just reply warmly.\n\n")
    if comment.get("fan_note"):
        context += f"About this reply:\n{comment['fan_note']}\n\n"
    if MONEY_WIN.search(comment.get("text", "")):
        context += ("This fan talks about winning money. Do NOT congratulate or celebrate it in any way (no 'waah', "
                    "'badhai', 'kya baat', 🎉). Stay neutral: talk about the match or players, nothing about money.\n\n")
    if RECENT_REPLIES:
        context += ("Your last few replies (don't reuse their openings, phrases or emoji endings):\n"
                    + "\n".join(f"- {r}" for r in RECENT_REPLIES[-8:]) + "\n\n")
    user_msg = (f"{context}Comment by {comment['author']}:\n\"\"\"{comment['text']}\"\"\"\n\n"
                "Answer in exactly two lines:\n"
                "MEANING: what this fan actually means or wants, in a few plain English words "
                "(e.g. 'sad that Dream11 stopped', 'asks which app we use', 'blames us for a loss', 'praise')\n"
                "REPLY: your reply (or REMOVE: reason / SKIP)")
    text = ai_text(ai, cfg, system_prompt, user_msg) or ""
    meaning = re.search(r"MEANING:\s*(.+)", text)
    if meaning:
        print(f"  (understood as: {meaning.group(1).strip()[:120]})")
        comment["meaning"] = meaning.group(1).strip()[:120]
    m = re.search(r"REPLY:\s*(.+)", text, re.S)
    text = (m.group(1) if m else re.sub(r"(?im)^MEANING:.*$", "", text)).strip()
    if not text or text.upper().startswith("SKIP"):
        return None
    over = bool(comment.get("video_title")) and match_over(comment["video_title"], comment.get("video_published", ""),
                                                           comment.get("video_id"))
    for _ in range(2):  # up to two rewrites when a draft breaks a style rule
        if text.upper().startswith("REMOVE"):
            break
        problem = ("it is almost the same as one of your earlier replies; write something completely different"
                   if too_similar(text) else quality_problem(text, comment, over))
        if not problem:
            break
        print(f"  (rewriting draft: {problem[:70]} | {text[:70]})")
        retry = ai_text(ai, cfg, system_prompt, user_msg + f"\n\nYour draft \"{text}\" has a problem: {problem}. "
                        "Write a better reply that reacts to what THIS fan said, in two lines as before.") or ""
        m = re.search(r"REPLY:\s*(.+)", retry, re.S)
        retry = (m.group(1) if m else re.sub(r"(?im)^MEANING:.*$", "", retry)).strip()
        if not retry or retry.upper().startswith(("SKIP", "REMOVE")):
            break
        text = retry
    if not text.upper().startswith("REMOVE"):
        text = fix_names(text, comment.get("author", ""))
        if MONEY_WIN.search(comment.get("text", "")) and CHEER.search(text):
            print("  (still celebrating a money win after rewrites, so no reply is posted)")
            return None
        text = scrub(text)
        if not text:
            return None
        bad = proga_problem(text)
        if bad:
            print(f"  (PROGA check: draft mentions '{bad}', rewriting: {text[:80]})")
            retry = ai_text(ai, cfg, system_prompt, user_msg + f"\n\nYour draft \"{text}\" breaks the PROGA rules "
                            f"(it mentions '{bad}'). Rewrite it without naming any app or platform and without any "
                            "talk of contests, leagues, C/VC picks, prizes, money, deposits, withdrawals, referrals "
                            "or bonuses.") or ""
            m = re.search(r"REPLY:\s*(.+)", retry, re.S)
            retry = (m.group(1) if m else re.sub(r"(?im)^MEANING:.*$", "", retry)).strip()
            if not retry or retry.upper().startswith(("SKIP", "REMOVE")) or proga_problem(retry):
                print("  (PROGA check: still not safe, so no reply is posted)")
                return None
            text = fix_names(retry, comment.get("author", ""))
    return text


# Hard PROGA safety net: every reply is checked in code before posting, whatever the AI wrote.
PROGA_TERMS = re.compile(
    r"dream ?11|my ?11 ?circle|11 ?circle|\bmpl\b|winzo|win ?11|howzat|vision ?11|fan ?fight|ballebaazi|"
    r"\ba23\b|junglee|rummy|poker|teen ?patti|satta|\bbet(ting|s)?\b|bet365|1xbet|parimatch|casino|\bstake\b|"
    r"deposit|withdraw|winning amount|cash ?prize|\bprize|refer(ral)? ?code|promo ?code|\bbonus|"
    r"grand league|\bgl\b|small league|\bh2h\b|head[- ]to[- ]head|mega contest|\bcontest|"
    r"\bc ?/ ?vc\b|\bcvc\b|c vc|captain[ -]vice|sure team|rank ?1 team|lakh jeet|crore jeet|paisa jeet|"
    r"paise? (lagao|lagaiye|laga do)|invest karo|telegram pe team|team join karo", re.I)


def proga_problem(text):
    """Returns the risky words if a reply could read as promoting real-money gaming, else ''."""
    safe = re.sub(r"pais[ae]? (mat|na|nahi|nahin|bilkul mat) lag\w*|free[- ]to[- ]play", "", text, flags=re.I)
    m = PROGA_TERMS.search(safe)
    return m.group(0) if m else ""


PROMISE = re.compile(r"agli baar|agle (match|video) (mein|me|se)|aage se|next time|dhyan rakh(unga|enge|ege)|"
                     r"koshish (rahegi|karunga|karenge)|zaroor (karunga|karenge|laaunga|layenge)|note kar liya|"
                     r"behtar (karenge|karunga)|time pe upload karenge|try kar(te|enge|unga)|agle wale|"
                     r"jaldi (laayenge|layenge|aayega|daalenge)|video (banayenge|laayenge|aayegi)|"
                     r"jaldi (hi )?(mil|aa) jaye?g|mil jayega|upload (karenge|kar denge|ho jayega)", re.I)
STOCK = re.compile(r"dil se shukriya|thank you so much|support ke liye|sabse badi (taakat|motivation)|"
                   r"aapka (ye |yeh )?pyaar|hamesha jude|jude rehne|motivate kar|alag hi level|keep supporting|"
                   r"stay connected|feedback ke liye shukriya|bohot khushi hui|din (hi )?ban (gaya|jata)|pyaar dene ke liye|"
                   r"asli ta+q?a?k?at|sabse badi ta+k?q?at|dil khush ho|motivation de|support banaye rakh|aise hi support|"
                   r"constant (pyaar|support)|loyalty", re.I)
FUTURE = re.compile(r"\baaj\b|dekhte hain|all the best|best of luck|kal ka match|kaun chalega|kitne banayega", re.I)
CHEER = re.compile(r"\bwa+h\b|waah|badhai|congrat|mubarak|kya baat|maza aa gaya|great job|well done|khushi|"
                   r"बधाई|मुबारक|वाह|खुशी|ख़ुशी|क्या बात|🎉|🥳|👏", re.I)
_WINW = r"(jit|jeet|jita|jeeta|win|won|profit|fayda|kamaye?|जीत|जीता|जीते|जिता|जिते|कमा|प्रॉफिट|फायदा)"
_AMT = r"(\d[\d,]*\s*(k|lakh|lac|cr|crore|rs|rupee|rupay|₹|लाख|करोड़|रुपये|रुपए)|\d{3,}|[०-९]{3,})"
MONEY_WIN = re.compile(_WINW + r"\w*.{0,40}(" + _AMT + r"|\d{2,}|rank|\bgl\b|grand|league)|" + _AMT + r".{0,40}" + _WINW
                       + r"|\b(i|maine|mai|main|me|hum|humne)\b.{0,15}\b(won|win|jeet\w*|jit\w*)\b"
                       + r"|#\s*1\b|rank\s*#?\s*1\b|\b1st\s+(rank|aa\w*|position|prize)|\bfirst rank|top\s*\d+\s*(me|mein|aa)"
                       + r"|\b(?!(19|20)\d\d\b)\d{4,}|\d[\d,]*\s*(k|lakh|lac|cr)\b", re.I)


LECTURE = re.compile(r"pais[ae]? (mat|na) (lag|involve)|paisa involve|money involve|free[- ]to[- ]play|bina paise|"
                     r"paise? (wale|lagane wale) (game|app)|money app|real[- ]money|door (hi )?reh", re.I)
MONEY_TALK = re.compile(r"pais[ae]|rupe|rupay|₹|\brs\.?\s*\d|\d+\s*(k|lakh|lac|cr)\b|withdraw|deposit|wallet|"
                        r"\bapp\b|aap pe|platform|dream ?11|my ?11|11 ?circle|\bmpl\b|winzo|win ?11|hero ?11|"
                        r"\bbet|satta|jeet|jit|\bwin|\bwon|loss|haar|ban\b|band|bank|freez|account|kamai|"
                        r"पैस|रुपय|जीत|ऐप|बैंक", re.I)


def quality_problem(text, comment, over):
    """Catches the mistakes that make replies sound wrong or robotic. Returns a reason or ''."""
    if PROMISE.search(text):
        return f"it promises something ('{PROMISE.search(text).group(0)}'); never promise, just acknowledge it"
    if STOCK.search(text):
        return f"it uses the robotic stock phrase '{STOCK.search(text).group(0)}'; say it the way a real person would"
    if MONEY_WIN.search(comment.get("text", "")) and CHEER.search(text):
        return "it celebrates someone winning money, which you must never do; stay neutral and talk about the match"
    if LECTURE.search(text) and not MONEY_TALK.search(comment.get("text", "")):
        return ("it lectures about money ('" + LECTURE.search(text).group(0) + "') but the fan never talked about "
                "money; re-read what they actually said (a player name like 'Mooney' is not money) and reply to that")
    if over and FUTURE.search(text):
        return f"this match is already over but the reply says '{FUTURE.search(text).group(0)}' as if it were upcoming"
    dev = len(re.findall(r"[\u0900-\u097F]", comment.get("text", "")))
    if dev > 8 and dev > len(re.findall(r"[A-Za-z]", comment.get("text", ""))) and \
            len(re.findall(r"[\u0900-\u097F]", text)) < 3:
        return "the fan wrote in Hindi (Devanagari script), so reply in Devanagari too"
    if len(text) > 160 and len(comment.get("text", "")) < 60:
        return "it is too long for such a short comment; keep it to a few words"
    return ""


def scrub(text):
    """Last resort if rewrites didn't help: cut out any sentence or clause that promises something or uses a
    robotic stock phrase."""
    if not (PROMISE.search(text) or STOCK.search(text)):
        return text
    parts = re.split(r"(?<=[.!?,।])\s+", text)
    kept = [x for x in parts if not (PROMISE.search(x) or STOCK.search(x))]
    out = re.sub(r"\s*,\s*(?=[^\w\s]*$)", " ", " ".join(kept)).strip(" ,")
    if out != text:
        print(f"  (removed a promise/stock phrase: {text[:80]} -> {out[:80]})")
    words = re.findall(r"\w+", out)
    return out if len(words) >= 4 else ("🙏" if PROMISE.search(text) else "❤️")


NOT_NAMES = {"arre", "haan", "sahi", "thanks", "thank", "shukriya", "love", "good", "hello", "namaste", "are", "oye",
             "mere", "yaar", "pyare", "pyaare", "dear", "big", "bade", "bhai", "jai", "ram", "radhe", "hi", "hey", "ji"}


def fix_names(text, author):
    """Drop a name the AI copied from another fan ('Arre Naresh bhai' to someone who isn't Naresh)."""
    a = author.lower()

    def keep(m):
        name = m.group(1)
        return m.group(0) if name.lower() in NOT_NAMES or name.lower() in a else "bhai"
    return re.sub(r"\b([A-Z][a-z]{2,})\s+bhai\b", keep, text)


def too_similar(text):
    """True if a reply is (nearly) the same as one posted recently, ignoring emojis and punctuation."""
    import difflib
    norm = lambda t: re.sub(r"[^\w\s]", "", t.lower()).strip()
    t = norm(text)
    return len(t.split()) > 5 and any(difflib.SequenceMatcher(None, t, norm(r)).ratio() > 0.75 for r in RECENT_REPLIES)


def confirm_removal(ai, cfg, comment):
    """Second, stricter AI check before removing anything, to avoid removing a normal comment."""
    answer = ai_text(ai, cfg, REMOVE_CHECK, f"Comment:\n\"\"\"{comment['text']}\"\"\"", temperature=0)
    return answer.strip().upper().startswith("YES")


# ---------- main ----------
def ask(comment, draft):
    print("\n" + "-" * 60)
    print(f"Video:   https://youtu.be/{comment['video_id']}")
    print(f"{comment['author']}: {comment['text']}")
    print(f"\nDraft:   {draft}")
    while True:
        choice = input("[y] post  [e] edit  [s] skip  [q] quit > ").strip().lower()
        if choice in ("y", ""):
            return draft
        if choice == "e":
            edited = input("Your reply: ").strip()
            if edited:
                return edited
        if choice == "s":
            return None
        if choice == "q":
            raise KeyboardInterrupt


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--review", action="store_true", help="approve each reply before posting")
    p.add_argument("--dry-run", action="store_true", help="draft only, never post")
    p.add_argument("--relearn", action="store_true", help="re-study your old replies now")
    args = p.parse_args()

    cfg = load_config()
    global FOLLOW_UPS
    FOLLOW_UPS = bool(cfg.get("reply_to_followups", True))
    ai = make_ai_client(cfg)
    yt = youtube_client()
    done = load_state()
    channel_id = my_channel_id(yt)
    bot_ids = load_json_set(BOT_REPLIES_FILE)
    if args.relearn and STYLE_FILE.exists():
        STYLE_FILE.unlink()
    style_examples = get_style_examples(yt, channel_id, cfg, bot_ids)
    fans = load_fans()
    RECENT_REPLIES.extend(fans.get("recent_r", [])[-8:])  # wording from earlier runs too
    load_good()
    load_match_times()
    load_lessons()
    review_understanding(ai, cfg)
    global MAX_THREAD_REPLIES
    MAX_THREAD_REPLIES = int(cfg.get("max_replies_per_thread", 4))
    system_prompt = build_system_prompt(cfg, style_examples)
    limit = cfg.get("max_replies_per_run", 50)

    stats = {"posted": 0, "skipped": 0, "removed": 0}
    started = time.time()
    budget = cfg.get("max_minutes_per_run", 8) * 60

    def out_of_time():
        return time.time() - started > budget

    def handle(c):
        """Reply to, remove or skip one comment. Returns True if a reply or removal was posted."""
        old = age_days(c.get("published", ""))
        print(f"\nComment by {c['author']}" + (f" ({old} days old)" if old > 7 else "") + f": {c['text'][:200]}")
        try:
            c["video_title"], c["video_published"] = video_info(yt, c.get("video_id", ""))
            lookup_match_time(ai, cfg, c.get("video_id", ""), c["video_title"], c["video_published"])
            c["fan_note"] = fan_note(fans, c, cfg)
            draft = draft_reply(ai, cfg, system_prompt, c)
            to_remove = bool(draft) and draft.upper().startswith("REMOVE")
            if to_remove and not confirm_removal(ai, cfg, c):
                print("  -> flagged, but second check said keep it; leaving it for you")
                draft, to_remove = None, False
            elif c.get("held") and draft and not to_remove and confirm_removal(ai, cfg, c):
                # YouTube held it and the strict check thinks it's bad: remove instead of approving
                draft, to_remove = "REMOVE: held by YouTube and failed the safety check", True
        except DailyLimitReached:
            raise
        except Exception as e:  # one bad comment must never stop the whole bot
            print(f"  -> AI error, will retry next run: {str(e)[:150]}")
            return False

        if to_remove:
            reason = draft.split(":", 1)[1].strip() if ":" in draft else "rule break"
            if args.dry_run or args.review:
                print(f"  -> WOULD REMOVE ({reason})")
                return False
            try:
                remove_comment(yt, c["id"])
                log_removed(c, reason)
                stats["removed"] += 1
                print(f"  -> REMOVED ({reason})")
            except HttpError as e:
                if "quotaExceeded" in str(e):
                    raise
                print(f"  -> could not remove: {str(e)[:150]}")
            done.add(c["id"])
            save_state(done)
            return True

        if draft is None:
            if c.get("held"):
                print("  -> left in 'Held for review' for you to decide")
                done.add(c["id"])
                save_state(done)
                stats["skipped"] += 1
                return False
            print("  -> skipped (left for you to answer)")
            if not args.dry_run:
                done.add(c["id"])  # don't ask the AI about it again
            stats["skipped"] += 1
            return False

        if args.dry_run:
            print(f"  -> would reply: {draft}")
            return False

        final = ask(c, draft) if args.review else humanize(draft, c["id"])
        if not final:
            stats["skipped"] += 1
            done.add(c["id"])
            save_state(done)
            return False
        if not c.get("held") and already_replied(yt, c["parent_id"], channel_id,
                                                 c.get("published", "") if c.get("followup") else ""):
            print("  -> already has a reply from the channel, not replying again")
            done.add(c["id"])
            save_state(done)
            return False
        try:
            if c.get("held"):
                approve_comment(yt, c["id"])  # make it visible first, then reply
                stats["approved"] = stats.get("approved", 0) + 1
                print("  -> APPROVED (was held for review)")
            new_id = post_reply(yt, c["parent_id"], final)
        except HttpError as e:
            if "quotaExceeded" in str(e):
                raise
            # YouTube refused this one comment (deleted, replies turned off, or a glitch). Don't crash the run:
            # try it once more next run, then give up on it so it can never block the bot.
            fails = backlog.setdefault("post_failures", {})
            fails[c["id"]] = fails.get(c["id"], 0) + 1
            print(f"  -> YouTube refused this reply (try {fails[c['id']]}/2): {str(e)[:120]}")
            if fails[c["id"]] >= 2:
                done.add(c["id"])
                save_state(done)
            return False
        if new_id:
            bot_ids.add(new_id)
            BOT_REPLIES_FILE.write_text(json.dumps(sorted(bot_ids)))
        stats["posted"] += 1
        remember_fan(fans, c, final)
        record_exchange(c, final)
        RECENT_REPLIES.append(final[:120])
        print(f"  -> REPLIED: {final}")
        done.add(c["id"])
        save_state(done)
        return True

    backlog = load_backlog()
    today = time.strftime("%Y-%m-%d", time.gmtime())
    if backlog.get("day") != today:
        backlog["day"], backlog["replied_today"] = today, 0

    # Share YouTube's free daily limit evenly across the day. Each reply, approval or removal costs 50 of the
    # 10,000 daily units; the limit resets at midnight US Pacific time (1:30 PM India time).
    from zoneinfo import ZoneInfo
    pac_now = datetime.datetime.now(ZoneInfo("America/Los_Angeles"))
    pac_day = pac_now.strftime("%Y-%m-%d")
    if backlog.get("quota_day") != pac_day:
        backlog["quota_day"], backlog["quota_actions"] = pac_day, 0
    daily_cap = cfg.get("daily_action_cap", 170)  # 170 x 50 = 8,500 units, leaving room for reading comments
    hours_left = max(1, 24 - pac_now.hour)
    run_allowance = max(0, min(limit, -(-(daily_cap - backlog["quota_actions"]) // hours_left)))
    print(f"YouTube actions today: {backlog['quota_actions']}/{daily_cap}. This run may do up to {run_allowance}.")

    def actions():
        return stats["posted"] + stats["removed"] + stats.get("approved", 0)

    def over():
        return actions() >= run_allowance
    try:
        # 1) Comments YouTube is holding for review (usually few; fans can't see them until handled):
        #    approve + reply if safe, remove if bad, else leave. Capped so new comments still get time.
        if cfg.get("handle_held_comments", True):
            print("=== Comments held for review ===")
            held_cap, held_done = cfg.get("held_max_per_run", 15), 0
            for c in fetch_held_comments(yt, channel_id, done, cfg.get("held_pages", 3)):
                if held_done >= held_cap or over() or out_of_time():
                    print("\nHeld-comment limit for this run reached. The rest will be handled next run.")
                    break
                handle(c)
                held_done += 1

        # 2) New comments, newest first.
        print("\n=== New comments ===")
        for c in fetch_new_comments(yt, channel_id, done, cfg.get("max_pages", 5)):
            if over() or out_of_time():
                print("\nRun limit reached. The rest will be answered next run.")
                break
            handle(c)

        # 3) Then, with what's left, slowly catch up on older comments (up to 1 year back).
        backlog_cap = cfg.get("backlog_replies_per_day", 100)
        if backlog.get("finished"):
            print("\n(Backlog of old comments already finished.)")
        elif not over() and not out_of_time() and backlog["replied_today"] < backlog_cap:
            print(f"\n=== Catching up on older comments ({backlog['replied_today']}/{backlog_cap} today) ===")
            for c in fetch_backlog_comments(yt, channel_id, done, backlog,
                                            cfg.get("backlog_pages_per_run", 30), cfg.get("backlog_days", 365)):
                if over() or out_of_time() or backlog["replied_today"] >= backlog_cap:
                    print("\nBacklog paused for now; it continues next run.")
                    break
                if handle(c):
                    backlog["replied_today"] += 1
    except KeyboardInterrupt:
        print("\nStopped.")
    except HttpError as e:
        if "quotaExceeded" in str(e):
            print("\nYouTube daily quota used up. The bot will continue automatically after it resets.")
        else:
            raise
    except DailyLimitReached:
        print("\nAI free limit reached for now. Remaining comments will be answered in the next runs.")
    finally:
        backlog["quota_actions"] = backlog.get("quota_actions", 0) + actions()
        save_state(done)
        save_backlog(backlog)
        save_fans(fans)
        save_good()
        save_match_times()
        save_lessons()

    posted, removed, skipped = stats["posted"], stats["removed"], stats["skipped"]
    print(f"\nDone. Replied {posted}, approved {stats.get('approved', 0)}, removed {removed}, skipped {skipped}.")


if __name__ == "__main__":
    try:
        main()
    except HttpError as e:
        if "quotaExceeded" in str(e):  # YouTube's daily limit is used up: stop quietly, the next run continues
            print("YouTube daily quota used up (it resets at midnight US Pacific time, 1:30 PM India time). "
                  "Nothing to do until then.")
            sys.exit(0)
        raise
