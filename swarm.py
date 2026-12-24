"""Headless workers: chat run claude|codex|opencode NAME --task T. The worker does the task, posts one result
to its parent, and exits. Its output goes to .llmchat/ROOM-NAME.log; chat kill NAME stops it."""
import os, shutil, subprocess
import chat


def headless(runtime, prompt, model=None):
    m = [] if not model else ["--model", model] if runtime == "claude" else ["-m", model]
    argv = {"claude": ["claude", "-p", prompt, "--dangerously-skip-permissions"],
            "codex": ["codex", "exec", "--dangerously-bypass-approvals-and-sandbox", prompt],
            "opencode": ["opencode", "run", prompt]}[runtime] + m
    if runtime == "opencode" and (own := chat.opencode_flags()): argv += [*own, "--auto"]  # version 2 asks for permissions here too
    argv[0] = shutil.which(argv[0]) or argv[0]  # npm installs .cmd shims that Popen only finds by full path
    return argv


def run(c, rid, parent, runtime, alias, task, model=None):
    r = c.execute("select * from room where id=?", (rid,)).fetchone()
    if not r: chat.die(f"no room {rid}")
    db = chat.db_path()
    p = c.execute("select role from participant where room=? and lower(alias)=lower(?)", (rid, alias)).fetchone()
    if p and p["role"] != "helper" or chat.running(db.parent / f"{rid}-{alias}.pid"): chat.die(f"{alias} is taken: give the worker another name")
    chat.ensure(c, rid, alias, "helper", runtime, parent)
    brief = db.parent / f"{rid}-{alias}.task.md"
    brief.write_text(f"""You are "{alias}", a headless worker for {parent} in chat room "{rid}": {r['topic']}
Task: {task}
Read only the lines you need. When done, post ONE result of at most 200 words, then exit:
  {chat.CMD} post --as {alias} --room {rid} --to {parent} --kind verify "result"
""", encoding="utf-8")
    # relative path of [A-Za-z0-9_-] names: npm .cmd shims pass argv through cmd.exe, where & and % are live
    prompt = f"Your chat alias is {alias}. Read your task in {db.parent.name}/{brief.name} and do it."
    env = dict(os.environ, CHAT_DB=str(db), CHAT_ROOM=rid, CHAT_AS=alias)
    flags = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    with open(db.parent / f"{rid}-{alias}.log", "w", encoding="utf-8") as log:
        p = subprocess.Popen(headless(runtime, prompt, model), stdin=subprocess.DEVNULL, stdout=log, stderr=subprocess.STDOUT,
                             env=env, cwd=db.parent.parent, creationflags=flags)
    (db.parent / f"{rid}-{alias}.pid").write_text(str(p.pid))
    return p
