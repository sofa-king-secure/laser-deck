"""Laser Deck server: this PC holds the Bluetooth link, browsers just talk to it.

  python server.py          this PC only  (http://localhost:8502)
  python server.py --lan    also phones on your network (no password: private LAN/VPN only)
"""
import argparse
import asyncio
import ipaddress
import json
import random
import re
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from bleak import BleakClient, BleakScanner

PAGE = Path(__file__).with_name("index.html")
PROFILES = [tuple(f"0000{u}-0000-1000-8000-00805f9b34fb" for u in p)
            for p in (("ff00", "ff02", "ff01"), ("ffe0", "ffe1", "ffe1"))]
# only the frames the page produces: power, drawing, point-play, built-in mode
ALLOWED = re.compile(r"(B0B1B2B3(FF|00)B4B5B6B7|F0F1F2F3[0-9A-F]{36,8100}F4F5F6F7|"
                     r"70717073[0-9A-F]{64}74757677|C0C1C2C3[0-9A-F]{100,300}C4C5C6C7)")
POWER_OFF = "B0B1B2B300B4B5B6B7"


class Projector:
    def __init__(self):
        self.client = None
        self.write_char = None
        self.info = "Not connected"
        self.gen = 0  # STOP bumps this, dropping queued and in-flight sends
        self.lock = asyncio.Lock()
        self.connect_lock = asyncio.Lock()

    @property
    def ready(self):
        return bool(self.client and self.client.is_connected and self.write_char)

    def state(self):
        return {"ready": self.ready, "info": self.info if self.ready else "Not connected"}

    async def write(self, frame, gen):
        data = bytes.fromhex(frame)
        for i in range(0, len(data), 20):
            if gen != self.gen or not self.client or not self.client.is_connected:
                return False
            await self.client.write_gatt_char(self.write_char, data[i:i + 20], response=False)
            await asyncio.sleep(0.02)
        return True

    async def connect(self):
        async with self.connect_lock:
            if self.ready:
                return self.state()
            device = await BleakScanner.find_device_by_filter(
                lambda d, adv: (adv.local_name or d.name or "").startswith(("ELF", "TD5322A")), timeout=10)
            if not device:
                raise RuntimeError("No projector found. Close the phone app and check range.")
            client = BleakClient(device)
            await client.connect()
            try:
                found = {s.uuid.lower() for s in client.services}
                profile = next((p for p in PROFILES if p[0] in found), None)
                if not profile:
                    raise RuntimeError("LightElf service not found")
                buf, got = bytearray(), asyncio.Event()

                def on_notify(_, data):
                    buf.extend(data)
                    if b"\xe0\xe1\xe2\xe3" in buf and buf.endswith(b"\xe4\xe5\xe6\xe7"):
                        got.set()

                await client.start_notify(profile[2], on_notify)
                await asyncio.sleep(0.2)
                r = [random.randrange(256) for _ in range(4)]
                self.client, self.write_char = client, profile[1]
                async with self.lock:
                    await self.write("E0E1E2E3" + bytes(r).hex().upper() + "E4E5E6E7", self.gen)
                await asyncio.wait_for(got.wait(), 8)
                reply = bytes(buf[buf.rfind(b"\xe0\xe1\xe2\xe3"):]).hex().upper()
                token = bytes(v & 255 for v in (((r[0] + 55) >> 1) - 10, 7 + ((r[1] - 68) << 1),
                                                15 + ((r[2] + 97) >> 1), 87 + ((r[3] - 127) >> 1)))
                if reply[-24:-16] not in (token.hex().upper(), "8AC5624F"):
                    raise RuntimeError("Projector check failed")
                kind, version = int(reply[-14:-12], 16), int(reply[-12:-10], 16)
                if kind != 0 or version >= 0x30:
                    raise RuntimeError(f"Unsupported hardware: type {kind:02X}, fw {version:02X}")
                self.info = f"{device.name} · type {kind:02X} · fw {version:02X}"
            except BaseException:
                self.client = self.write_char = None
                await client.disconnect()
                raise
            return self.state()

    async def disconnect(self):
        self.gen += 1
        client, self.client, self.write_char = self.client, None, None
        if client:
            await client.disconnect()
        return self.state()

    async def send(self, commands, gen):
        async with self.lock:
            if not self.ready:
                raise RuntimeError("Projector is not connected")
            for frame in commands:
                if not await self.write(frame, gen):
                    return {"sent": False}
                await asyncio.sleep(0.12)
        return {"sent": True}

    async def stop(self):
        self.gen += 1
        gen = self.gen
        async with self.lock:
            if not self.ready:
                raise RuntimeError("Projector is not connected")
            for _ in range(2):
                if not await self.write(POWER_OFF, gen):
                    raise RuntimeError("Off command not sent")
                await asyncio.sleep(0.4)
        return {"sent": True}


loop = asyncio.new_event_loop()
projector = None


def run(coro):
    return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=60)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def reply(self, code, body, kind="application/json"):
        if not isinstance(body, bytes):
            body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def host_ok(self):  # refuses DNS-rebinding: only an IP, localhost or this PC's name
        host = self.headers.get("Host", "").rsplit(":", 1)[0].strip("[]").lower()
        if host in ("localhost", socket.gethostname().lower(), socket.gethostname().lower() + ".local"):
            return True
        try:
            ipaddress.ip_address(host)
            return True
        except ValueError:
            return False

    def do_GET(self):
        if not self.host_ok():
            return self.reply(403, {"error": "bad host"})
        if self.path == "/api/status":
            return self.reply(200, projector.state())
        if self.path in ("/", "/index.html"):
            return self.reply(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        self.reply(404, {"error": "not found"})

    def do_POST(self):
        # the custom header means other websites can't drive this from your browser
        if not self.host_ok() or self.headers.get("X-Laser-Deck") != "1":
            return self.reply(403, {"error": "forbidden"})
        gen = projector.gen
        try:
            length = int(self.headers.get("Content-Length", 0))
            if not 0 <= length <= 40000:
                return self.reply(413, {"error": "too large"})
            body = json.loads(self.rfile.read(length) or b"{}")
            if self.path == "/api/connect":
                return self.reply(200, run(projector.connect()))
            if self.path == "/api/disconnect":
                return self.reply(200, run(projector.disconnect()))
            if self.path == "/api/stop":
                return self.reply(200, run(projector.stop()))
            if self.path == "/api/send":
                cmds = body.get("commands", [])
                if not (0 < len(cmds) <= 4 and all(isinstance(c, str) and ALLOWED.fullmatch(c)
                                                   and len(c) % 2 == 0 for c in cmds)):
                    return self.reply(400, {"error": "command not allowed"})
                return self.reply(200, run(projector.send(cmds, gen)))
            self.reply(404, {"error": "not found"})
        except Exception as err:
            self.reply(500, {"error": str(err) or type(err).__name__})


def main():
    global projector
    args = argparse.ArgumentParser()
    args.add_argument("--lan", action="store_true", help="allow other devices on your network")
    args.add_argument("--port", type=int, default=8502)
    opt = args.parse_args()
    threading.Thread(target=loop.run_forever, daemon=True).start()

    async def make():
        return Projector()

    projector = run(make())
    server = ThreadingHTTPServer(("0.0.0.0" if opt.lan else "127.0.0.1", opt.port), Handler)
    print(f"Laser Deck: http://localhost:{opt.port}")
    if opt.lan:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            s.connect(("10.255.255.255", 1))
            print(f"On your phone: http://{s.getsockname()[0]}:{opt.port}")
        except OSError:
            print(f"On your phone: http://<this PC's IP>:{opt.port}")
        finally:
            s.close()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        if projector.ready:
            run(projector.stop())
            run(projector.disconnect())


if __name__ == "__main__":
    main()
