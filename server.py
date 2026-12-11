import asyncio
import os
import sys
import socket
import logging
import subprocess
import re
import urllib.request
import json
import concurrent.futures
from typing import Optional, List, Dict
from fastapi import FastAPI, HTTPException
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel
import uvicorn
from androidtvremote2 import AndroidTVRemote, CannotConnect, ConnectionClosed, InvalidAuth

# Set up logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger("HaierRemoteServer")

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
CERT_PATH = os.path.join(BASE_DIR, "cert.pem")
KEY_PATH = os.path.join(BASE_DIR, "key.pem")
CONFIG_PATH = os.path.join(BASE_DIR, "tv_config.json")
DEFAULT_TV_IP = "192.168.10.4"


def load_saved_tv_ip() -> str:
    try:
        if os.path.exists(CONFIG_PATH):
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
                ip = str(data.get("tv_ip", "")).strip()
                if ip:
                    return ip
    except Exception:
        pass
    return DEFAULT_TV_IP


def save_tv_ip(ip: str):
    try:
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump({"tv_ip": ip.strip()}, f, indent=2)
    except Exception as e:
        logger.warning(f"Could not save TV IP to config: {e}")

def get_local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"

LOCAL_LAN_IP = get_local_ip()

app = FastAPI(title="Haier Smart TV PC & Mobile Remote")

class TVManager:
    def __init__(self, host: str = DEFAULT_TV_IP):
        self.host = host
        self.cert_path = CERT_PATH
        self.key_path = KEY_PATH
        self.remote: Optional[AndroidTVRemote] = None
        self.connected = False
        self.needs_pairing = False
        self.pairing_active = False
        self.last_error: Optional[str] = None
        
        # TV State info
        self.is_on: Optional[bool] = None
        self.volume_level: Optional[int] = None
        self.is_muted: Optional[bool] = None
        self.current_app: Optional[str] = None
        self._lock = asyncio.Lock()
        self._auto_scanned_on_boot = False

    def _setup_remote(self):
        if self.remote is not None:
            try:
                self.remote.disconnect()
            except Exception:
                pass
        self.remote = AndroidTVRemote(
            client_name="HaierRemoteController",
            certfile=self.cert_path,
            keyfile=self.key_path,
            host=self.host
        )
        self.remote.add_is_on_updated_callback(self._on_is_on_updated)
        self.remote.add_volume_info_updated_callback(self._on_volume_updated)
        self.remote.add_current_app_updated_callback(self._on_current_app_updated)
        self.remote.add_is_available_updated_callback(self._on_available_updated)

    def _on_is_on_updated(self, is_on: bool):
        self.is_on = is_on
        logger.info(f"TV is_on: {is_on}")

    def _on_volume_updated(self, volume_info):
        if volume_info:
            self.volume_level = getattr(volume_info, 'level', None)
            self.is_muted = getattr(volume_info, 'muted', None)
            logger.info(f"Volume: {self.volume_level}, Muted: {self.is_muted}")

    def _on_current_app_updated(self, current_app: str):
        self.current_app = current_app
        logger.info(f"Current app: {current_app}")

    def _on_available_updated(self, is_available: bool):
        self.connected = is_available
        logger.info(f"TV available: {is_available}")

    async def init_connection(self):
        async with self._lock:
            self._setup_remote()
            try:
                await self.remote.async_generate_cert_if_missing()
                await self.remote.async_connect()
                self.connected = True
                self.needs_pairing = False
                self.last_error = None
                self.remote.keep_reconnecting(self._on_invalid_auth)
                save_tv_ip(self.host)
                logger.info(f"Successfully connected to TV at {self.host}")
            except InvalidAuth:
                self.connected = False
                self.needs_pairing = True
                self.last_error = "Device needs pairing"
                save_tv_ip(self.host)
                logger.warning("TV authentication needed. Pairing required.")
            except CannotConnect as e:
                self.connected = False
                self.last_error = f"Cannot connect to TV at {self.host}: {e}"
                logger.error(self.last_error)
                if not self._auto_scanned_on_boot:
                    self._auto_scanned_on_boot = True
                    asyncio.create_task(self._auto_discover_and_connect())
            except Exception as e:
                self.connected = False
                self.last_error = str(e)
                logger.error(f"Unexpected connection error: {e}")

    def _on_invalid_auth(self):
        self.connected = False
        self.needs_pairing = True
        logger.warning("Received invalid auth callback from TV")

    async def start_pairing(self):
        async with self._lock:
            self._setup_remote()
            await self.remote.async_generate_cert_if_missing()
            try:
                await self.remote.async_start_pairing()
                self.pairing_active = True
                self.last_error = None
                logger.info("Pairing challenge started. TV should display code.")
                return True
            except Exception as e:
                self.pairing_active = False
                self.last_error = f"Failed to start pairing: {e}"
                logger.error(self.last_error)
                raise e

    async def finish_pairing(self, code: str):
        async with self._lock:
            if not self.remote:
                raise RuntimeError("No active pairing session")
            try:
                await self.remote.async_finish_pairing(code.strip())
                self.pairing_active = False
                self.needs_pairing = False
                logger.info("Pairing finished successfully! Re-establishing connection...")
            except Exception as e:
                self.last_error = f"Pairing failed: {e}"
                logger.error(self.last_error)
                raise e

        # Reconnect with new auth credentials
        await self.init_connection()
        return self.connected

    async def send_key(self, key_name: str, direction: str = "SHORT"):
        if not self.remote or not self.connected:
            try:
                await self.init_connection()
            except Exception:
                pass
            if not self.connected:
                raise RuntimeError("TV is not connected. Please pair or check IP.")
        
        key_upper = key_name.upper().strip()
        try:
            self.remote.send_key_command(key_upper, direction)
            return True
        except ConnectionClosed:
            self.connected = False
            self.last_error = "Connection lost. Reconnecting..."
            logger.warning("Connection closed when sending key. Triggering reconnect.")
            asyncio.create_task(self.init_connection())
            raise RuntimeError("Connection lost to TV. Please retry in a second.")
        except Exception as e:
            logger.error(f"Error sending key {key_upper}: {e}")
            raise e

    async def send_text(self, text: str):
        if not self.remote or not self.connected:
            raise RuntimeError("TV is not connected.")
        try:
            self.remote.send_text(text)
            return True
        except Exception as e:
            logger.error(f"Error sending text: {e}")
            raise e

    async def launch_app(self, app_link: str):
        if not self.remote or not self.connected:
            raise RuntimeError("TV is not connected.")
        try:
            self.remote.send_launch_app_command(app_link)
            return True
        except Exception as e:
            logger.error(f"Error launching app {app_link}: {e}")
            raise e

    async def _auto_discover_and_connect(self):
        logger.info("Saved TV IP unreachable; running automatic LAN discovery...")
        loop = asyncio.get_event_loop()
        devices = await loop.run_in_executor(None, scan_local_network_for_tvs)
        if devices:
            best_ip = devices[0]["ip"]
            if best_ip != self.host:
                logger.info(f"Auto-discovered TV at {best_ip}; switching host and connecting...")
                self.set_host(best_ip)
                await self.init_connection()

    def set_host(self, new_host: str):
        self.host = new_host.strip()
        self.connected = False
        self.needs_pairing = False
        save_tv_ip(self.host)

def probe_single_ip(ip: str) -> Optional[Dict]:
    # Check common Android TV / Google Cast ports
    for port in [6466, 8008, 6467, 8009, 5555]:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(0.35)
        try:
            if s.connect_ex((ip, port)) == 0:
                s.close()
                name = "Haier Android TV"
                try:
                    url = f"http://{ip}:8008/setup/eureka_info?params=name"
                    req = urllib.request.Request(url, headers={"User-Agent": "HaierRemoteDiscovery"})
                    with urllib.request.urlopen(req, timeout=1.0) as resp:
                        d = json.loads(resp.read().decode())
                        if "name" in d and d["name"]:
                            name = d["name"]
                except Exception:
                    pass
                return {"ip": ip, "name": name, "port": port}
        except Exception:
            pass
        finally:
            s.close()
    return None

def scan_local_network_for_tvs() -> List[Dict]:
    prefix = ".".join(LOCAL_LAN_IP.split(".")[:3]) + "."
    found = []
    
    # 1. Prioritize current host IP
    if tv_mgr.host:
        curr = probe_single_ip(tv_mgr.host)
        if curr:
            found.append(curr)
    
    # 2. Check ARP table for other dynamic candidates
    try:
        out = subprocess.run(["arp", "-a"], capture_output=True, text=True).stdout
        for line in out.splitlines():
            m = re.search(r"(\d+\.\d+\.\d+\.\d+)\s+([0-9a-fA-F-]+)", line)
            if m:
                ip = m.group(1)
                if ip.startswith(prefix) and ip != LOCAL_LAN_IP and ip != prefix + "1" and ip != prefix + "255":
                    if not any(d["ip"] == ip for d in found):
                        p = probe_single_ip(ip)
                        if p:
                            found.append(p)
    except Exception:
        pass

    # 3. If still nothing found, sweep the subnet concurrently
    if not found:
        with concurrent.futures.ThreadPoolExecutor(max_workers=60) as executor:
            futs = {executor.submit(probe_single_ip, f"{prefix}{i}"): f"{prefix}{i}" for i in range(1, 255) if f"{prefix}{i}" != LOCAL_LAN_IP}
            for f in concurrent.futures.as_completed(futs):
                res = f.result()
                if res and not any(d["ip"] == res["ip"] for d in found):
                    found.append(res)

    return found

tv_mgr = TVManager(load_saved_tv_ip())

# Request Models
class KeyRequest(BaseModel):
    key: str
    direction: Optional[str] = "SHORT"

class TextRequest(BaseModel):
    text: str

class LaunchRequest(BaseModel):
    app: str

class CharRequest(BaseModel):
    char: str

class PairConfirmRequest(BaseModel):
    code: str

class IpRequest(BaseModel):
    ip: str

@app.on_event("startup")
async def startup_event():
    logger.info("Initializing background connection to TV...")
    asyncio.create_task(tv_mgr.init_connection())

@app.get("/api/status")
async def get_status():
    return {
        "tv_ip": tv_mgr.host,
        "local_ip": LOCAL_LAN_IP,
        "connected": tv_mgr.connected,
        "needs_pairing": tv_mgr.needs_pairing,
        "pairing_active": tv_mgr.pairing_active,
        "is_on": tv_mgr.is_on,
        "volume_level": tv_mgr.volume_level,
        "is_muted": tv_mgr.is_muted,
        "current_app": tv_mgr.current_app,
        "last_error": tv_mgr.last_error
    }

@app.post("/api/pair/start")
async def pair_start():
    try:
        await tv_mgr.start_pairing()
        return {"success": True, "message": "Pairing started! Check your TV screen for the code."}
    except Exception as e:
        return JSONResponse(status_code=500, content={"success": False, "error": str(e)})

@app.post("/api/pair/confirm")
async def pair_confirm(req: PairConfirmRequest):
    try:
        success = await tv_mgr.finish_pairing(req.code)
        return {"success": success, "message": "Paired successfully!" if success else "Pairing saved, connecting..."}
    except Exception as e:
        return JSONResponse(status_code=400, content={"success": False, "error": str(e)})

@app.post("/api/key")
async def send_key(req: KeyRequest):
    try:
        await tv_mgr.send_key(req.key, req.direction or "SHORT")
        return {"success": True, "key": req.key}
    except Exception as e:
        return JSONResponse(status_code=400, content={"success": False, "error": str(e)})

@app.post("/api/text")
async def send_text(req: TextRequest):
    try:
        await tv_mgr.send_text(req.text)
        return {"success": True, "text": req.text}
    except Exception as e:
        return JSONResponse(status_code=400, content={"success": False, "error": str(e)})

@app.post("/api/type_char")
async def type_char(req: CharRequest):
    ch = req.char
    try:
        if ch in ("\b", "BACKSPACE", "DEL"):
            await tv_mgr.send_key("KEYCODE_DEL")
        elif ch in ("\n", "ENTER"):
            await tv_mgr.send_key("KEYCODE_ENTER")
        elif ch in (" ", "SPACE"):
            await tv_mgr.send_key("KEYCODE_SPACE")
        else:
            await tv_mgr.send_text(ch)
        return {"success": True, "char": ch}
    except Exception as e:
        return JSONResponse(status_code=400, content={"success": False, "error": str(e)})

@app.post("/api/launch")
async def launch_app(req: LaunchRequest):
    try:
        await tv_mgr.launch_app(req.app)
        return {"success": True, "app": req.app}
    except Exception as e:
        return JSONResponse(status_code=400, content={"success": False, "error": str(e)})

@app.post("/api/reconnect")
async def reconnect():
    asyncio.create_task(tv_mgr.init_connection())
    return {"success": True, "message": "Reconnecting initiated"}

@app.post("/api/ip")
async def update_ip(req: IpRequest):
    tv_mgr.set_host(req.ip)
    asyncio.create_task(tv_mgr.init_connection())
    return {"success": True, "tv_ip": tv_mgr.host}

@app.post("/api/discover")
async def discover_tvs_endpoint():
    loop = asyncio.get_event_loop()
    devices = await loop.run_in_executor(None, scan_local_network_for_tvs)
    if devices:
        # Auto-select the first discovered TV
        best = devices[0]
        tv_mgr.set_host(best["ip"])
        asyncio.create_task(tv_mgr.init_connection())
        return {
            "success": True,
            "message": f"Found TV ({best['name']}) at {best['ip']}",
            "selected_ip": best["ip"],
            "devices": devices
        }
    else:
        return {
            "success": False,
            "message": "No active Smart TV found. Please make sure TV is turned ON and on the same Wi-Fi.",
            "selected_ip": tv_mgr.host,
            "devices": []
        }

# Serve static frontend and PWA root files
STATIC_DIR = os.path.join(BASE_DIR, "static")
if os.path.exists(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

@app.get("/manifest.json")
async def get_manifest():
    return FileResponse(os.path.join(STATIC_DIR, "manifest.json"))

@app.get("/service-worker.js")
async def get_sw():
    return FileResponse(os.path.join(STATIC_DIR, "service-worker.js"), media_type="application/javascript")

@app.get("/")
async def read_index():
    index_file = os.path.join(STATIC_DIR, "index.html")
    if os.path.exists(index_file):
        return FileResponse(index_file)
    return {"message": "Haier TV Remote Server is running. index.html not found."}

if __name__ == "__main__":
    port = 5000
    print(f"Starting Haier Smart TV Remote on http://localhost:{port} and http://{LOCAL_LAN_IP}:{port}")
    uvicorn.run("server:app", host="0.0.0.0", port=port, reload=False)
