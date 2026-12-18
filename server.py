"""Football Hero online server.
It pairs two players with a room code and passes their messages back and forth,
keeps the leaderboard, and works out everyone's online rating.

The leaderboard is saved to a GitHub gist so it survives the server going to sleep.
On Render, set two environment variables: GITHUB_TOKEN (a token with the gist permission)
and GIST_ID (the id from your gist's link). Without them it still works, it just forgets
everything when the server sleeps."""
import asyncio
import json
import os
import random
import time
import urllib.request

from websockets.asyncio.server import serve

LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ"   # no I or O so codes are easy to read out
rooms = {}    # code -> {"host": connection, "guest": connection or None, "ids": {"host": id, "guest": id}}
players = {}  # player id -> {"name", "stars", "titles", "rating", "wins", "losses", "seen"}
START_RATING = 1000
GIST_FILE = "leaderboard.json"
TOKEN = os.environ.get("GITHUB_TOKEN", "")
GIST_ID = os.environ.get("GIST_ID", "")
ADMIN_KEY = os.environ.get("ADMIN_KEY", "")   # the admin password, so only you can start admin abuse
EVENTS_FILE = "events.json"
dirty = False

# admin abuse: boosts every player gets while they're on. Times are when they run out
events = {"money": 1, "money_until": 0, "free_packs_until": 0, "free_entry_until": 0, "abilities_until": 0,
          "gift": None, "message": "", "message_until": 0}


# ---------- saving the leaderboard to a gist ----------

def gist_request(method, body=None):
    req = urllib.request.Request(f"https://api.github.com/gists/{GIST_ID}", method=method,
                                 data=json.dumps(body).encode() if body else None)
    req.add_header("Authorization", f"Bearer {TOKEN}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("User-Agent", "football-hero-server")
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def load_players():
    global players
    if not (TOKEN and GIST_ID):
        print("No GITHUB_TOKEN / GIST_ID, the leaderboard won't be saved")
        return
    try:
        files = gist_request("GET")["files"]
        if GIST_FILE in files:
            players = json.loads(files[GIST_FILE]["content"] or "{}")
        if EVENTS_FILE in files:
            events.update(json.loads(files[EVENTS_FILE]["content"] or "{}"))
        print(f"Loaded {len(players)} players")
    except Exception as e:
        print("Couldn't load the leaderboard:", e)


def save_players():
    if not (TOKEN and GIST_ID):
        return
    try:
        gist_request("PATCH", {"files": {GIST_FILE: {"content": json.dumps(players)},
                                         EVENTS_FILE: {"content": json.dumps(events)}}})
    except Exception as e:
        print("Couldn't save the leaderboard:", e)


async def saver():
    """saves at most every 20 seconds, and only if something changed"""
    global dirty
    while True:
        await asyncio.sleep(20)
        if dirty:
            dirty = False
            await asyncio.to_thread(save_players)


# ---------- leaderboard and ratings ----------

def player(pid, name=None):
    p = players.setdefault(pid, {"name": "Player", "stars": 0, "titles": 0, "rating": START_RATING,
                                 "wins": 0, "losses": 0})
    if name:
        p["name"] = str(name)[:16]
    p["seen"] = int(time.time())
    return p


def top(key, count=10):
    ranked = sorted(players.items(), key=lambda kv: kv[1].get(key, 0), reverse=True)
    return [{"id": pid, "name": p["name"], "value": p.get(key, 0)} for pid, p in ranked[:count]]


def place(pid, key):
    ranked = sorted(players, key=lambda k: players[k].get(key, 0), reverse=True)
    return ranked.index(pid) + 1 if pid in ranked else None


def rate(winner, loser):
    """Elo: beating someone better gets you more points"""
    w, l = player(winner), player(loser)
    expected = 1 / (1 + 10 ** ((l["rating"] - w["rating"]) / 400))
    change = max(4, round(32 * (1 - expected)))
    w["rating"] += change
    l["rating"] = max(0, l["rating"] - change)
    w["wins"] += 1
    l["losses"] += 1
    return change


def events_now():
    """what's on right now, with how many seconds each thing has left"""
    now = time.time()
    left = lambda key: max(0, int(events[key] - now))
    gift = events["gift"] if events["gift"] and events["gift"]["until"] > now else None
    return {"t": "events",
            "money": events["money"] if left("money_until") else 1, "money_left": left("money_until"),
            "free_packs_left": left("free_packs_until"), "free_entry_left": left("free_entry_until"),
            "abilities_left": left("abilities_until"),
            "gift": {"id": gift["id"], "amount": gift["amount"]} if gift else None,
            "message": events["message"] if left("message_until") else "", "message_left": left("message_until")}


def admin_action(msg):
    """you starting admin abuse from the game's admin panel"""
    now = time.time()
    minutes = max(1, min(60 * 24 * 7, int(msg.get("minutes", 60))))
    action = msg.get("action")
    if action == "money":
        events["money"] = max(1, min(10, int(msg.get("times", 2))))
        events["money_until"] = now + minutes * 60
    elif action in ("free_packs", "free_entry", "abilities"):
        events[action + "_until"] = now + minutes * 60
    elif action == "gift":
        events["gift"] = {"id": os.urandom(6).hex(), "amount": max(0, min(1000000, int(msg.get("amount", 1000)))),
                          "until": now + 24 * 3600}   # people have a day to log on and get it
    elif action == "message":
        events["message"] = str(msg.get("text", ""))[:60]
        events["message_until"] = now + minutes * 60
    elif action == "stop":
        events.update(money=1, money_until=0, free_packs_until=0, free_entry_until=0, abilities_until=0,
                      gift=None, message="", message_until=0)


async def lobby_message(ws, msg):
    """things you can ask the server without being in a room"""
    global dirty
    t = msg.get("t")
    if t == "events":
        await ws.send(json.dumps(events_now()))
        return
    if t == "admin":
        if not ADMIN_KEY:
            await ws.send(json.dumps({"t": "error", "text": "Set ADMIN_KEY on Render first"}))
        elif msg.get("key") != ADMIN_KEY:
            await ws.send(json.dumps({"t": "error", "text": "Wrong admin key"}))
        else:
            admin_action(msg)
            dirty = True
            await ws.send(json.dumps(events_now()))
        return
    pid = str(msg.get("id", ""))[:40]
    if t == "score" and pid:
        p = player(pid, msg.get("name"))
        p["stars"] = max(0, int(msg.get("stars", 0)))
        p["titles"] = max(0, int(msg.get("titles", 0)))
        dirty = True
    if t in ("score", "board"):
        me = players.get(pid)
        await ws.send(json.dumps({
            "t": "board",
            "stars": top("stars"), "titles": top("titles"), "rating": top("rating"),
            "me": {"rating": me["rating"] if me else START_RATING, "wins": me["wins"] if me else 0,
                   "losses": me["losses"] if me else 0,
                   "places": {k: place(pid, k) for k in ("stars", "titles", "rating")} if me else {}},
        }))


# ---------- rooms ----------

def new_code():
    while True:
        code = "".join(random.choice(LETTERS) for _ in range(4))
        if code not in rooms:
            return code


def health(connection, request):
    """Render checks the server is alive with a normal web request, anything that isn't a websocket gets this"""
    if request.headers.get("Upgrade", "").lower() != "websocket":
        return connection.respond(200, "Football Hero server is running\n")
    return None


async def handler(ws):
    global dirty
    room = role = None
    try:
        async for raw in ws:
            if room is None:
                # not in a room yet: create, join, or leaderboard stuff
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if msg.get("t") == "create":
                    room, role = new_code(), "host"
                    rooms[room] = {"host": ws, "guest": None, "ids": {"host": str(msg.get("id", ""))}}
                    await ws.send(json.dumps({"t": "room", "code": room}))
                elif msg.get("t") == "join":
                    code = str(msg.get("code", "")).upper().strip()
                    r = rooms.get(code)
                    if not r:
                        await ws.send(json.dumps({"t": "error", "text": "No room with that code"}))
                    elif r["guest"]:
                        await ws.send(json.dumps({"t": "error", "text": "That room is full"}))
                    else:
                        r["guest"] = ws
                        r["ids"]["guest"] = str(msg.get("id", ""))
                        room, role = code, "guest"
                        await r["host"].send(json.dumps({"t": "start", "role": "host"}))
                        await ws.send(json.dumps({"t": "start", "role": "guest"}))
                else:
                    await lobby_message(ws, msg)
                continue

            r = rooms.get(room)
            if not r:
                continue
            # the host says who won, the server sorts out both players' ratings
            if role == "host" and raw.startswith('{"t":"result"'):
                msg = json.loads(raw)
                ids = r["ids"]
                if ids.get("host") and ids.get("guest") and not r.get("rated"):
                    r["rated"] = True
                    player(ids["host"], msg.get("host_name"))
                    player(ids["guest"], msg.get("guest_name"))
                    host_won = msg.get("winner") == "host"
                    winner, loser = (ids["host"], ids["guest"]) if host_won else (ids["guest"], ids["host"])
                    change = rate(winner, loser)
                    dirty = True
                    for who, conn in (("host", r["host"]), ("guest", r["guest"])):
                        won = (who == "host") == host_won
                        try:
                            await conn.send(json.dumps({"t": "rated", "change": change if won else -change,
                                                        "rating": players[ids[who]]["rating"]}))
                        except Exception:
                            pass
                continue
            # anything else goes to the other player
            other = r["guest" if role == "host" else "host"]
            if other:
                try:
                    await other.send(raw)
                except Exception:
                    pass
    finally:
        r = rooms.pop(room, None) if room else None
        if r:
            other = r["guest" if role == "host" else "host"]
            if other:
                try:
                    await other.send(json.dumps({"t": "left"}))
                except Exception:
                    pass


async def main():
    await asyncio.to_thread(load_players)
    asyncio.create_task(saver())
    port = int(os.environ.get("PORT", 8765))
    async with serve(handler, "0.0.0.0", port, process_request=health, max_size=2 ** 20) as server:
        print(f"Football Hero server on port {port}")
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
