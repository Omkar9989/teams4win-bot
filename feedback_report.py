"""
Viewer feedback reports: reads recent comments and summarises what viewers
like, complain about, request and ask.

Usage:
  python feedback_report.py --period daily     # last 1 day   -> feedback_daily.md
  python feedback_report.py --period weekly    # last 7 days  -> feedback_weekly.md
  python feedback_report.py --period monthly   # last 30 days -> feedback_monthly.md
Each report is also archived in reports/ so weekly/monthly reviews can compare with the last one.
"""
import argparse
import datetime
import time

import auto_reply as bot  # reuses the bot's YouTube login and Gemini setup

PERIODS = {"daily": 1, "weekly": 7, "monthly": 30}
ARCHIVE = bot.BASE / "reports"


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
    p.add_argument("--period", choices=PERIODS, default="weekly")
    args = p.parse_args()
    period, days = args.period, PERIODS[args.period]
    report_file = bot.BASE / f"feedback_{period}.md"
    title = f"{period.capitalize()} viewer review"

    cfg = bot.load_config()
    ai = bot.make_ai_client(cfg)
    yt = bot.youtube_client()
    channel_id = bot.my_channel_id(yt)

    pages = {"daily": 3, "weekly": 10, "monthly": 30}[period]  # 1 YouTube quota unit per page
    comments = fetch_recent_comments(yt, channel_id, days, pages)
    print(f"Read {len(comments)} comments from the last {days} days.")
    now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=5, minutes=30)))
    stamp = now.strftime("%d %b %Y, %I:%M %p IST")

    previous = report_file.read_text(encoding="utf-8")[:4000] if report_file.exists() else ""

    if not comments:
        report_file.write_text(f"# {title}\n\n_{stamp}_\n\nNo new comments in the last {days} days.\n",
                               encoding="utf-8")
        return

    titles = video_titles(yt, [c["video_id"] for c in comments])
    lines = [f'[{titles.get(c["video_id"], "unknown video")}] (likes {c["likes"]}) {c["text"]}' for c in comments]

    compare = ""
    if previous and period != "daily":
        compare = f"""
## What changed since the last {period} review
(compare with the previous review below: what improved, what got worse, new requests, repeated complaints)

Previous {period} review, for comparison:
\"\"\"{previous}\"\"\"
"""
    length = {"daily": 250, "weekly": 500, "monthly": 800}[period]

    prompt = f"""You are a helpful analyst for the YouTube channel "{cfg['channel_name']}".
About the channel: {cfg['channel_description']}
This is the {period.upper()} review.

Below are {len(comments)} viewer comments from the last {days} days, each with its video title and likes.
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
{compare}
Rules: keep the whole report under {length} words. Do not recommend or name any betting or real-money gaming app,
and do not suggest making paid-contest (GL/SL/H2H) content; if viewers ask for that, just report it as a request
and note it can't be covered under India's online gaming law (PROGA).

Comments:
""" + "\n".join(lines)

    report = ask_ai(ai, cfg, prompt)
    text = f"# {title}\n\n_{stamp} · {len(comments)} comments · last {days} days_\n\n{report}\n"
    report_file.write_text(text, encoding="utf-8")
    ARCHIVE.mkdir(exist_ok=True)
    (ARCHIVE / f"{now:%Y-%m-%d}-{period}.md").write_text(text, encoding="utf-8")
    print(f"Saved {report_file.name}")


if __name__ == "__main__":
    main()
