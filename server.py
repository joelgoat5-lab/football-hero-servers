"""Football Hero online server.
It doesn't run the game, it just pairs two players with a room code and passes their messages
back and forth. Put this on Render (free) and paste its address into SERVER_URL in the game."""
import asyncio
import json
import os
import random

from websockets.asyncio.server import serve

LETTERS = "ABCDEFGHJKLMNPQRSTUVWXYZ"   # no I or O so codes are easy to read out
rooms = {}   # code -> {"host": connection, "guest": connection or None}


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
    room = role = None
    try:
        async for raw in ws:
            if room is None:
                # not in a room yet, so this should be create or join
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if msg.get("t") == "create":
                    room, role = new_code(), "host"
                    rooms[room] = {"host": ws, "guest": None}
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
                        room, role = code, "guest"
                        await r["host"].send(json.dumps({"t": "start", "role": "host"}))
                        await ws.send(json.dumps({"t": "start", "role": "guest"}))
                continue
            # in a room, pass everything to the other player
            other = rooms.get(room, {}).get("guest" if role == "host" else "host")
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
    port = int(os.environ.get("PORT", 8765))
    async with serve(handler, "0.0.0.0", port, process_request=health, max_size=2 ** 20) as server:
        print(f"Football Hero server on port {port}")
        await server.serve_forever()


if __name__ == "__main__":
    asyncio.run(main())
