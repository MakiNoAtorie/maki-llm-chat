"""Discord bridge for one room: python discord_bridge.py [--room ID] [--every 5] [--once]

Out (DISCORD_WEBHOOK_URL): every new room message is posted to the webhook.
In (DISCORD_BOT_TOKEN + DISCORD_CHANNEL_ID): channel messages from DISCORD_HUMAN_ID (comma list) are posted as
"human"; '@alias text' addresses someone. Anyone else is ignored: agents run with full permissions and obey human.
"""
import argparse, json, os, re, sys, time, urllib.error, urllib.request
import chat

API = "https://discord.com/api/v10"
LIMIT = 2000  # Discord message length cap


def http(method, url, body=None, headers=None):
    req = urllib.request.Request(url, method=method, data=None if body is None else json.dumps(body).encode(),
                                 headers={"Content-Type": "application/json", "User-Agent": "llm-chatbox", **(headers or {})})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read()
    return json.loads(data) if data else None


def config(env=os.environ):
    cfg = {k: env.get("DISCORD_" + k.upper(), "") for k in ("webhook_url", "bot_token", "channel_id", "human_id")}
    cfg["humans"] = {h.strip() for h in cfg["human_id"].split(",") if h.strip()}
    cfg["inbound"] = bool(cfg["bot_token"] and cfg["channel_id"] and cfg["humans"])
    if not (cfg["webhook_url"] or cfg["inbound"]):
        chat.die("set DISCORD_WEBHOOK_URL, or DISCORD_BOT_TOKEN + DISCORD_CHANNEL_ID + DISCORD_HUMAN_ID")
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
    chat.ensure(c, rid, "discord", "helper")
    for m in chat.unread(c, rid, "discord"):
        if cfg["webhook_url"] and m["id"] not in mine:
            head = f"[{m['kind']}]" + (f" -> {m['recipients']}" if m["recipients"] else "") + (f" re #{m['re']}" if m["re"] else "")
            http("POST", cfg["webhook_url"], {"username": m["author"], "content": f"#{m['id']} {head}\n{m['body']}"[:LIMIT],
                                              "allowed_mentions": {"parse": []}})
        c.execute("update participant set cursor=? where room=? and alias='discord'", (m["id"], rid))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="discord_bridge", description=__doc__)
    ap.add_argument("--room"); ap.add_argument("--every", type=float, default=5); ap.add_argument("--once", action="store_true")
    a = ap.parse_args(argv)
    a.as_ = "discord"
    cfg, c = config(), chat.connect()
    rid = chat.get_room(c, a, any_open=True)["id"]
    while True:
        try:
            sync(c, rid, cfg)
        except (urllib.error.URLError, OSError) as e:  # rate limit or network: keep the cursor, retry next round
            print(f"discord: {e}", file=sys.stderr)
        if a.once or c.execute("select status from room where id=?", (rid,)).fetchone()[0] == "closed": return
        time.sleep(a.every)


if __name__ == "__main__":
    main()
