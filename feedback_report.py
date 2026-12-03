"""
Viewer feedback report: reads recent comments and summarises what viewers
like, complain about, request and ask. Writes feedback_report.md.

Usage:
  python feedback_report.py            # last 7 days
  python feedback_report.py --days 3
"""
import argparse
import datetime
import time

import auto_reply as bot  # reuses the bot's YouTube login and Gemini setup

REPORT = bot.BASE / "feedback_report.md"


def fetch_recent_comments(yt, channel_id, days, max_pages):
    cutoff = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=days)
    comments, page_token = [], None
    for _ in range(max_pages):
        res = yt.commentThreads().list(
            part="snippet",
            allThreadsRelatedToChannelId=channel_id,
            order="time",
            maxResults=100,
            textFormat="plainText",
            pageToken=page_token,
        ).execute()
        for thread in res.get("items", []):
            s = thread["snippet"]["topLevelComment"]["snippet"]
            if s.get("authorChannelId", {}).get("value") == channel_id:
                continue
            when = datetime.datetime.fromisoformat(s["publishedAt"].replace("Z", "+00:00"))
            if when < cutoff:
                return comments
            comments.append({
                "video_id": s.get("videoId", ""),
                "likes": s.get("likeCount", 0),
                "text": s.get("textDisplay", "")[:400],
            })
        page_token = res.get("nextPageToken")
        if not page_token:
            break
    return comments


def video_titles(yt, ids):
    titles = {}
    ids = [i for i in dict.fromkeys(ids) if i]
    for i in range(0, len(ids), 50):
        res = yt.videos().list(part="snippet", id=",".join(ids[i:i + 50])).execute()
        for v in res.get("items", []):
            titles[v["id"]] = v["snippet"]["title"]
    return titles


def ask_ai(ai, cfg, prompt):
    provider, client = ai
    if provider != "gemini":
        msg = client.messages.create(model=cfg.get("model", "claude-sonnet-5-5"), max_tokens=3000,
                                     messages=[{"role": "user", "content": prompt}])
        return msg.content[0].text
    from google.genai import types
    last_err = None
    for model in bot.gemini_models(client, cfg):
        for attempt in range(2):
            try:
                res = client.models.generate_content(
                    model=model, contents=prompt,
                    config=types.GenerateContentConfig(max_output_tokens=8192, temperature=0.3),
                )
                if res.text and res.text.strip():
                    print(f"  [{model}] ok")
                    return res.text.strip()
                break
            except Exception as e:
                last_err = e
                print(f"  [{model}] error: {str(e)[:120]}")
                if "503" in str(e) and attempt == 0:
                    time.sleep(5)
                    continue
                break
    raise last_err or RuntimeError("No Gemini model gave an answer")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--days", type=int, default=7)
    args = p.parse_args()

    cfg = bot.load_config()
    ai = bot.make_ai_client(cfg)
    yt = bot.youtube_client()
    channel_id = bot.my_channel_id(yt)

    comments = fetch_recent_comments(yt, channel_id, args.days, cfg.get("feedback_pages", 10))
    print(f"Read {len(comments)} comments from the last {args.days} days.")
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
    stamp = now.strftime("%d %b %Y, %I:%M %p IST")

    if not comments:
        REPORT.write_text(f"# Viewer feedback report\n\n_{stamp}_\n\nNo new comments in the last {args.days} days.\n",
                          encoding="utf-8")
        return

    titles = video_titles(yt, [c["video_id"] for c in comments])
    lines = [f'[{titles.get(c["video_id"], "unknown video")}] (likes {c["likes"]}) {c["text"]}' for c in comments]

    prompt = f"""You are a helpful analyst for the YouTube channel "{cfg['channel_name']}".
About the channel: {cfg['channel_description']}

Below are {len(comments)} viewer comments from the last {args.days} days, each with its video title and likes.
Write a short, practical feedback report for the creator in simple English. You may quote short comment
snippets in their original language. Never include usernames. Give rough counts (e.g. "about 12 comments").

Use exactly these sections (markdown headings):
## Overall mood
1-2 sentences.
## What viewers love
## Complaints and problems
## Requests and suggestions
(matches, teams, leagues, topics, video formats or upload timings they ask for, most requested first)
## Common questions
## Video-by-video notes
(only videos with something notable)
## Top 5 things to do next
Concrete actions for the creator.

Rules: keep the whole report under 500 words. Do not recommend or name any betting or real-money gaming app,
and do not suggest making paid-contest (GL/SL/H2H) content; if viewers ask for that, just report it as a request
and note it can't be covered under India's online gaming law (PROGA).

Comments:
""" + "\n".join(lines)

    report = ask_ai(ai, cfg, prompt)
    REPORT.write_text(f"# Viewer feedback report\n\n_{stamp} · {len(comments)} comments · last {args.days} days_\n\n"
                      + report + "\n", encoding="utf-8")
    print(f"Saved {REPORT.name}")


if __name__ == "__main__":
    main()
