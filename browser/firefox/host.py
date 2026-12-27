#!/usr/bin/python3
"""Firefox Native Messaging host. No public listener, browser startup or shutdown."""

import asyncio
import contextlib
import io
import json
import os
from pathlib import Path
import re
import struct
import sys
import tempfile

ROOT = Path("/run/fh-owner-firefox/bot")
CONTROL = ROOT / "owner.sock"
SCREEN = ROOT / "screen.sock"
HEADER = struct.Struct("=I")
MAX_REQUEST = 64 * 1024


def frame():
    from PIL import ImageGrab
    image = ImageGrab.grab(xdisplay=":99")
    out = io.BytesIO()
    image.convert("RGB").save(out, format="JPEG", quality=72)
    return out.getvalue()


class Screen:
    """Only these two temporary processes belong to a visit. Firefox owns the tab."""
    def __init__(self):
        self.helpers = []
        self.key = None
        self.lock = asyncio.Lock()

    async def stop(self):
        for proc in reversed(self.helpers):
            if proc.returncode is None:
                with contextlib.suppress(ProcessLookupError):
                    proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), 4)
                except asyncio.TimeoutError:
                    proc.kill()
                    await proc.wait()
        self.helpers.clear()
        self.key = None

    async def run(self, *args):
        self.helpers.append(await asyncio.create_subprocess_exec(
            "timeout", "-k", "3s", "900", *args, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL))

    async def command(self, req):
        async with self.lock:
            key = req["key"]
            if req["op"] == "unshare":
                if self.key == key:
                    await self.stop()
                return {"state": "closed"}
            if not re.fullmatch(r"[a-zA-Z0-9]{8}", key):
                return {"state": "invalid"}
            await self.stop()
            SCREEN.unlink(missing_ok=True)
            with tempfile.NamedTemporaryFile(mode="w", delete=False) as secret:
                secret.write(key + "\n")
            try:
                await self.run("x11vnc", "-display", ":99", "-localhost", "-rfbport", "5902", "-forever",
                               "-shared", "-quiet", "-noclipboard", "-passwdfile", "rm:" + secret.name)
                await self.run("websockify", "--web", "/usr/share/novnc", "--unix-listen", str(SCREEN),
                               "--unix-listen-mode", "0600", "127.0.0.1:5902")
                for _ in range(60):
                    await asyncio.sleep(.1)
                    if any(p.returncode is not None for p in self.helpers):
                        break
                    if SCREEN.is_socket() and not Path(secret.name).exists():
                        self.key = key
                        return {"state": "shared"}
                return {"state": "unavailable"}
            finally:
                Path(secret.name).unlink(missing_ok=True)
                if self.key is None:
                    await self.stop()


class Host:
    def __init__(self):
        self.screen = Screen()
        self.seq = 0
        self.pending = {}
        self.lock = asyncio.Lock()

    async def request(self, req):
        op = req["op"]
        if op == "frame":
            return await asyncio.to_thread(frame)
        if op in ("share", "unshare"):
            return await self.screen.command(req)
        if op not in ("status", "open", "fill", "submit"):
            return {"state": "invalid"}
        async with self.lock:
            self.seq += 1
            reply = asyncio.get_running_loop().create_future()
            self.pending[self.seq] = reply
            try:
                data = json.dumps({**req, "serial": self.seq}, ensure_ascii=False).encode()
                sys.stdout.buffer.write(HEADER.pack(len(data)) + data)
                sys.stdout.buffer.flush()
                return await asyncio.wait_for(reply, 10)
            finally:
                self.pending.pop(self.seq, None)

    async def handle(self, reader, writer):
        try:
            async with asyncio.timeout(15):
                req = json.loads(await reader.readline())
                result = await self.request(req)
                writer.write(result if isinstance(result, bytes) else json.dumps(result).encode())
                await writer.drain()
        except (OSError, KeyError, TypeError, ValueError, TimeoutError):
            pass
        finally:
            writer.close()

    async def serve(self):
        pipe = asyncio.StreamReader()
        await asyncio.get_running_loop().connect_read_pipe(lambda: asyncio.StreamReaderProtocol(pipe), sys.stdin.buffer)

        async def receive():
            length, = HEADER.unpack(await pipe.readexactly(HEADER.size))
            if length > MAX_REQUEST:
                raise ValueError("unexpected native message size")
            return json.loads(await pipe.readexactly(length))

        if (await receive()).get("ready") is not True:
            return
        CONTROL.unlink(missing_ok=True)
        async with await asyncio.start_unix_server(self.handle, CONTROL, limit=MAX_REQUEST):
            try:
                while True:
                    message = await receive()
                    pending = self.pending.get(message.get("serial"))
                    if pending and not pending.done():
                        pending.set_result(message["result"])
            except asyncio.IncompleteReadError:
                pass
            finally:
                await self.screen.stop()


if __name__ == "__main__":
    os.umask(0o077)
    asyncio.run(Host().serve())
