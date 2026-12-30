import aiohttp
from aiohttp import web, WSCloseCode
import asyncio
import asyncssh
import base64
import os
import re
from pathlib import Path


LOGIN_TIMEOUT = 10
TIMEOUT = 120
SSH_HOST = web.AppKey("ssh_host", str)
SSH_PORT = web.AppKey("ssh_port", int)


last_user_id = 0


async def http_handler(request):
    return web.FileResponse(Path(__file__).with_name("index.html"))


async def websocket_handler(request):
    global last_user_id

    ws = web.WebSocketResponse(receive_timeout=TIMEOUT)
    await ws.prepare(request)

    try:
        msg = await ws.receive(timeout=LOGIN_TIMEOUT)
        if msg.type != aiohttp.WSMsgType.TEXT or len(msg.data) > 16384:
            raise ValueError
        key, nick = msg.data.split(",", 1)
        nick = base64.b64decode(nick, validate=True).decode("ascii")
        if not re.fullmatch(r"[A-Za-z0-9_.+-]{0,16}", nick):
            raise ValueError
        key = asyncssh.import_private_key(base64.b64decode(key, validate=True))
    except asyncio.TimeoutError:
        await ws.close(code=WSCloseCode.INTERNAL_ERROR, message=b"Login timed out")
        return ws
    except (ValueError, asyncssh.KeyImportError):
        await ws.close(code=WSCloseCode.INVALID_TEXT, message=b"Invalid login")
        return ws

    last_user_id += 1
    options = asyncssh.SSHClientConnectionOptions(
        client_keys=[key],
        agent_path="",
        connect_timeout=15
    )
    try:
        async with asyncssh.connect(
            request.app[SSH_HOST],
            port=request.app[SSH_PORT],
            username=nick or f"Web{last_user_id}",
            password="",
            options=options
        ) as conn:
            process = await asyncio.wait_for(conn.create_process("", encoding=None), 10)
            async with process:
                async def ssh_to_ws():
                    while True:
                        chunk = await process.stdout.read(4096)
                        if not chunk:
                            break
                        await ws.send_bytes(chunk)

                async def ws_to_ssh():
                    async for msg in ws:
                        if msg.type == aiohttp.WSMsgType.BINARY:
                            process.stdin.write(msg.data)
                            await asyncio.wait_for(process.stdin.drain(), TIMEOUT)
                        elif msg.type == aiohttp.WSMsgType.TEXT and msg.data.strip():
                            cmd, *args = msg.data.split()
                            if cmd == "resize" and len(args) == 2:
                                cols, rows = args
                                if all(0 < len(v) < 10 and v.isascii() and v.isdigit() for v in args):
                                    cols = int(cols)
                                    rows = int(rows)
                                    process.change_terminal_size(cols, rows)

                loop = asyncio.get_running_loop()
                tasks = [
                    loop.create_task(ssh_to_ws()),
                    loop.create_task(ws_to_ssh()),
                ]
                try:
                    done_first, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                    for coro in done_first:
                        coro.result()
                finally:
                    for task in tasks:
                        task.cancel()
                    await asyncio.gather(*tasks, return_exceptions=True)
    except (OSError, asyncssh.Error, asyncio.TimeoutError):
        await ws.close(code=WSCloseCode.INTERNAL_ERROR, message=b"Connection failed")
    finally:
        await ws.close()

    return ws


def create_app():
    port = os.getenv("SSH_PORT", "22")
    if not (port.isascii() and port.isdigit() and len(port) <= 5 and 1 <= int(port) <= 65535):
        raise ValueError("SSH_PORT must be an integer from 1 to 65535")

    app = web.Application()
    app[SSH_HOST] = os.getenv("SSH_HOST", "habra.chat")
    app[SSH_PORT] = int(port)
    app.add_routes([
        web.get("/chat", http_handler),
        web.get("/chat/", http_handler),
        web.get("/chat/ws", websocket_handler),
    ])
    return app


if __name__ == "__main__":
    web.run_app(create_app(), port=2023)
