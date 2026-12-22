"""Discord bridge for one room, run by: chat discord [--room ID] [--every 5] [--once]

Out (DISCORD_WEBHOOK_URL): every new room message is posted to the webhook.
In (DISCORD_BOT_TOKEN + DISCORD_CHANNEL_ID): channel messages from DISCORD_HUMAN_ID (comma list) are posted as
"human"; '@alias text' addresses someone. Anyone else is ignored: agents run with full permissions and obey human.
The same settings can be saved once with `llm-chat --discord` (SAVED); environment variables win over the file.
"""
import getpass, json, os, re, urllib.error, urllib.request
from pathlib import Path
import chat

SAVED = Path.home() / ".llm-chat" / "discord.json"  # in the user's profile, never in a repo: it holds the bot token
KEYS = ("webhook_url", "bot_token", "channel_id", "human_id")

API = "https://discord.com/api/v10"
LIMIT = 2000  # Discord message length cap


def http(method, url, body=None, headers=None):
    req = urllib.request.Request(url, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "llm-chatbox", **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read()
    return json.loads(data) if data else None


def load(env=os.environ, saved=None):
    saved = SAVED if saved is None else saved
    file = json.loads(saved.read_text(encoding="utf-8")) if saved.exists() else {}
    cfg = {k: env.get("DISCORD_" + k.upper()) or file.get(k, "") for k in KEYS}
    cfg["humans"] = {h.strip() for h in cfg["human_id"].split(",") if h.strip()}
    cfg["inbound"] = bool(cfg["bot_token"] and cfg["channel_id"] and cfg["humans"])
    return cfg


def configured(**kw):
    cfg = load(**kw)
    return bool(cfg["webhook_url"] or cfg["inbound"])


def config(env=os.environ, saved=None):
    cfg = load(env, saved)
    if not (cfg["webhook_url"] or cfg["inbound"]):
        chat.die("run llm-chat --discord, or set DISCORD_WEBHOOK_URL, or DISCORD_BOT_TOKEN + DISCORD_CHANNEL_ID + DISCORD_HUMAN_ID")
    return cfg


def setup(saved=None, ask=input, secret=getpass.getpass):
    """Ask for the settings once, check each against Discord, save them for every later launch."""
    saved = SAVED if saved is None else saved
    old = json.loads(saved.read_text(encoding="utf-8")) if saved.exists() else {}
    print(f"Discord bridge setup; enter keeps the saved value. Saved to {saved}\n"
          "Room -> Discord needs only the webhook. Replying from Discord also needs the bot token and your user id.")
    keep = lambda v, k: v.strip() or old.get(k, "")
    cfg = {"webhook_url": keep(ask("Webhook URL (Edit Channel > Integrations > Webhooks > Copy URL): "), "webhook_url"),
           "bot_token": keep(secret("Bot token (Developer Portal > your app > Bot > Reset Token; hidden, enter skips): "), "bot_token"),
           "channel_id": keep(ask("Channel id (Developer Mode on, right-click the channel > Copy ID; enter: the webhook's): "), "channel_id"),
           "human_id": keep(ask("Your Discord user id (right-click your name > Copy ID; commas for several): "), "human_id")}
    ok = True
    def check(what, method, url, headers=None):
        nonlocal ok
        try:
            return http(method, url, headers=headers)
        except (urllib.error.URLError, OSError, ValueError) as e:  # ValueError: not a URL
            ok = False; print(f"  {what}: FAILED ({e})")
    if cfg["webhook_url"] and (w := check("webhook", "GET", cfg["webhook_url"])):
        cfg["channel_id"] = cfg["channel_id"] or w.get("channel_id", "")
        print(f"  webhook ok: posts as '{w.get('name')}' in channel {w.get('channel_id')}")
    if cfg["bot_token"]:
        hdr = {"Authorization": f"Bot {cfg['bot_token']}"}
        if me := check("bot token", "GET", f"{API}/users/@me", hdr): print(f"  bot ok: {me.get('username')}")
        if cfg["channel_id"] and check("bot reading the channel", "GET", f"{API}/channels/{cfg['channel_id']}/messages?limit=1", hdr) is not None:
            print("  bot can read the channel (turn on MESSAGE CONTENT INTENT in the portal, or texts arrive empty)")
    saved.parent.mkdir(parents=True, exist_ok=True)
    saved.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    print("saved" + ("" if ok else ", but fix the failures above") + ". Every llm-chat launch now starts the bridge for its room.")
    return cfg


def state_file(rid): return chat.db_path().parent / f"discord-{rid}.json"


def sync(c, rid, cfg):
    """One round: pull allowlisted Discord messages in, push new room messages out."""
    sf = state_file(rid)
    st = json.loads(sf.read_text()) if sf.exists() else {}
    mine = set()
    if cfg["inbound"] and c.execute("select status from room where id=?", (rid,)).fetchone()[0] == "open":
        hdr = {"Authorization": f"Bot {cfg['bot_token']}"}
        url = f"{API}/channels/{cfg['channel_id']}/messages?limit=" + (f"100&after={st['after']}" if "after" in st else "1")
        got = sorted(http("GET", url, headers=hdr) or [], key=lambda m: int(m["id"]))
        if "after" in st:  # first run only sets the baseline: no replay of old channel history
            for m in got:
                text = (m.get("content") or "").strip()
                if m.get("webhook_id") or m["author"].get("bot") or m["author"]["id"] not in cfg["humans"] or not text:
                    continue
                to = re.match(r"@([\w,-]+)\s+(.+)", text, re.S)
                with chat.tx(c):
                    chat.ensure(c, rid, "human", "human")
                    mine.add(chat.post(c, rid, "human", to[2] if to else text, to=to[1] if to else None))
        st["after"] = got[-1]["id"] if got else st.get("after", "0")
        sf.write_text(json.dumps(st))
    if not c.execute("select 1 from participant where room=? and alias='discord'", (rid,)).fetchone():
        chat.ensure(c, rid, "discord", "helper")  # a room from before the bridge: do not replay its history
        c.execute("update participant set cursor=coalesce((select max(id) from message where room=? and ts<?), 0) where room=? and alias='discord'",
                  (rid, chat.iso(chat.now() - chat.timedelta(minutes=10)), rid))
    for m in chat.unread(c, rid, "discord"):
        if cfg["webhook_url"] and m["id"] not in mine:
            head = f"[{m['kind']}]" + (f" -> {m['recipients']}" if m["recipients"] else "") + (f" re #{m['re']}" if m["re"] else "")
            # the room in the name: several rooms can share one channel
            who = re.sub("(?i)clyde", "c1yde", re.sub("(?i)discord", "d1scord", f"{m['author']} ({rid})"))[:80]  # Discord refuses both words
            try: http("POST", cfg["webhook_url"], {"username": who, "content": f"#{m['id']} {head}\n{m['body']}"[:LIMIT],
                                              "allowed_mentions": {"parse": []}})
            except urllib.error.HTTPError as e:
                if e.code != 400: raise
                print(f"discord refused #{m['id']}, skipped: {e}", flush=True)  # it would be refused forever
        c.execute("update participant set cursor=? where room=? and alias='discord'", (m["id"], rid))

