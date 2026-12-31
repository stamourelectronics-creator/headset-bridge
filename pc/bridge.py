"""
Headset Bridge - PC side.

  * Streams your PC screen to the phone in your AR headset (low-latency JPEG over WebSocket)
  * Turns your Joy-Cons into a virtual Xbox 360 controller that GTA V understands
  * Motion controls: real punch -> melee, real throw -> throw, tilt steering, flight-stick tilt
  * Head tracking from the phone -> camera look, real walking (steps) -> character walks
  * Rumble from the game is forwarded to the Joy-Cons (+ engine rumble, gesture hits)

Run START.bat (it installs everything and starts this file).
"""
import asyncio
import copy
import ctypes
import datetime
import ipaddress
import json
import math
import os
import socket
import sys
import threading
import time
from collections import deque

from aiohttp import web, WSMsgType

from joycon import JoyConManager

HERE = os.path.dirname(os.path.abspath(__file__))
WEB = os.path.join(HERE, "web")
CONFIG_PATH = os.path.join(HERE, "config.json")

# ---------------------------------------------------------------- config ---
DEFAULTS = {
    "port": 8443,
    "stream": {"width": 1280, "quality": 65, "fps": 45, "monitor": 0},
    "look": {"mode": "mouse", "counts_per_degree": 18.0, "stick_gain": 0.02},
    "gestures": {"enabled": True, "punch_g": 2.6, "throw_dps": 650.0, "throw_hand": "R"},
    "motion": {"steer_max_deg": 90.0, "pitch_max_deg": 35.0, "roll_max_deg": 45.0, "head_tilt_max_deg": 30.0, "deadzone": 0.05,
               "hand": "R"},
    "rumble": {"enabled": True, "strength": 0.8, "engine": True},
    "auto_vehicle_mode": True,
    "vehicle_mode": "DRIVE",
    "cal": {"steer": None, "pitch": None, "roll": None},
}


def deep_merge(base, extra):
    out = copy.deepcopy(base)
    for k, v in (extra or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def load_config():
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            return deep_merge(DEFAULTS, json.load(f))
    except (OSError, ValueError):
        return copy.deepcopy(DEFAULTS)


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


CFG = load_config()

# ----------------------------------------------------------- vector math ---
def norm(v):
    m = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / m for x in v]


def cross(a, b):
    return [a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0]]


def dot(a, b):
    return sum(x * y for x, y in zip(a, b))


def tilt_angle(cal, gravity):
    """Signed tilt (degrees) of current gravity vs calibrated neutral, around calibrated axis."""
    g0 = cal["g0"]
    g = norm(gravity)
    return math.degrees(math.atan2(dot(cross(g0, g), cal["axis"]), dot(g0, g)))


def clamp(v, lo=-1.0, hi=1.0):
    return lo if v < lo else hi if v > hi else v


def shape(v, deadzone):
    if abs(v) < deadzone:
        return 0.0
    return math.copysign((abs(v) - deadzone) / (1 - deadzone), v)


# ------------------------------------------------------------ mouse look ---
class Mouse:
    """Relative mouse movement via SendInput (works with games that use raw input)."""

    def __init__(self):
        self.ok = sys.platform == "win32"
        self.fx = 0.0
        self.fy = 0.0
        if not self.ok:
            return
        ULONG_PTR = ctypes.c_size_t

        class MOUSEINPUT(ctypes.Structure):
            _fields_ = [("dx", ctypes.c_long), ("dy", ctypes.c_long), ("mouseData", ctypes.c_ulong),
                        ("dwFlags", ctypes.c_ulong), ("time", ctypes.c_ulong), ("dwExtraInfo", ULONG_PTR)]

        class INPUT(ctypes.Structure):
            _fields_ = [("type", ctypes.c_ulong), ("mi", MOUSEINPUT)]

        self.MOUSEINPUT, self.INPUT = MOUSEINPUT, INPUT
        self.send = ctypes.windll.user32.SendInput

    def move(self, dx, dy):
        if not self.ok:
            return
        self.fx += dx
        self.fy += dy
        ix, iy = int(self.fx), int(self.fy)
        if ix == 0 and iy == 0:
            return
        self.fx -= ix
        self.fy -= iy
        inp = self.INPUT(0, self.MOUSEINPUT(ix, iy, 0, 0x0001, 0, 0))  # MOUSEEVENTF_MOVE
        self.send(1, ctypes.byref(inp), ctypes.sizeof(inp))


# ------------------------------------------------------- virtual gamepad ---
class Pad:
    def __init__(self):
        self.ok = False
        self.error = None
        self.rumble = (0.0, 0.0)  # (large, small) 0..1 from the game
        try:
            import vgamepad as vg
            self.vg = vg
            self.pad = vg.VX360Gamepad()
            self.pad.register_notification(callback_function=self._on_rumble)
            B = vg.XUSB_BUTTON
            self.BTN = {
                "A": B.XUSB_GAMEPAD_A, "B": B.XUSB_GAMEPAD_B, "X": B.XUSB_GAMEPAD_X, "Y": B.XUSB_GAMEPAD_Y,
                "LB": B.XUSB_GAMEPAD_LEFT_SHOULDER, "RB": B.XUSB_GAMEPAD_RIGHT_SHOULDER,
                "BACK": B.XUSB_GAMEPAD_BACK, "START": B.XUSB_GAMEPAD_START,
                "LS": B.XUSB_GAMEPAD_LEFT_THUMB, "RS": B.XUSB_GAMEPAD_RIGHT_THUMB,
                "UP": B.XUSB_GAMEPAD_DPAD_UP, "DOWN": B.XUSB_GAMEPAD_DPAD_DOWN,
                "LEFT": B.XUSB_GAMEPAD_DPAD_LEFT, "RIGHT": B.XUSB_GAMEPAD_DPAD_RIGHT,
            }
            self.ok = True
        except Exception as e:
            self.error = f"virtual controller unavailable: {e}"
            print("[pad]", self.error)
            print("[pad] Install ViGEmBus: https://github.com/nefarius/ViGEmBus/releases")

    def _on_rumble(self, client, target, large_motor, small_motor, led_number, user_data):
        self.rumble = (large_motor / 255.0, small_motor / 255.0)

    def apply(self, buttons, lx, ly, rx, ry, lt, rt):
        if not self.ok:
            return
        p = self.pad
        p.reset()
        for b in buttons:
            if b in self.BTN:
                p.press_button(button=self.BTN[b])
        p.left_joystick_float(x_value_float=clamp(lx), y_value_float=clamp(ly))
        p.right_joystick_float(x_value_float=clamp(rx), y_value_float=clamp(ry))
        p.left_trigger_float(value_float=clamp(lt, 0, 1))
        p.right_trigger_float(value_float=clamp(rt, 0, 1))
        p.update()


# Nintendo face buttons are mapped by POSITION so on-screen prompts match where your thumb goes.
NINTENDO_TO_XBOX = {
    "B": "A", "A": "B", "Y": "X", "X": "Y",
    "L": "LB", "R": "RB", "MINUS": "BACK", "PLUS": "START", "LS": "LS", "RS": "RS",
    "UP": "UP", "DOWN": "DOWN", "LEFT": "LEFT", "RIGHT": "RIGHT",
}

VALID_PAD = set(NINTENDO_TO_XBOX) | {"ZL", "ZR", "HOME", "CAPTURE"}

WIZARD = [
    ("steer_neutral", "STEERING 1/2: hold the RIGHT Joy-Con sideways in both hands like a steering wheel, level. Press A."),
    ("steer_turn", "STEERING 2/2: turn the wheel to the RIGHT about 45 degrees. Press A."),
    ("fly_neutral", "FLIGHT 1/3: hold the RIGHT Joy-Con upright like a flight stick, relaxed neutral. Press A."),
    ("fly_pitch", "FLIGHT 2/3: PULL it BACK toward you (nose up). Press A."),
    ("fly_roll", "FLIGHT 3/3: back to neutral, then tilt it to the RIGHT. Press A."),
]


# ------------------------------------------------------------ the engine ---
class Engine:
    MODES = ("FOOT", "DRIVE", "FLY")

    def __init__(self, jcm, pad, mouse):
        self.jcm, self.pad, self.mouse = jcm, pad, mouse
        self.mode = "FOOT"
        self.prev = set()
        self.pulses = {}            # xbox button / "RT" -> release time
        self.pending_mode = None    # (mode, at_time)
        self.home_down = None
        self.wizard = None          # index into WIZARD
        self.wizard_g0 = None
        self.wizard_msg = ""
        self.phone = {"walk": 0.0, "out": False, "last": 0.0, "roll": None}
        # Joy-Cons paired to the PHONE (PC without Bluetooth): relayed through the web page
        self.phone_pad = {"buttons": set(), "ls": (0.0, 0.0), "rs": (0.0, 0.0), "t": 0.0, "id": ""}
        self.rumble_out = (0.0, 0.0)
        self.look_acc = [0.0, 0.0]
        self.look_rate = [0.0, 0.0]
        self.look_enabled = True
        self.effect = 0.0           # gesture/hit rumble pulse until
        self.effect_amp = 0.0
        self.outbox = deque(maxlen=50)
        self.gesture = {}           # side -> {"t0", "peak_g"}
        self.cooldown = {}
        self.last_gesture = ""
        self.out = {}
        self.neutral_override = {}  # re-zeroed neutrals (Capture in a vehicle)
        threading.Thread(target=self._loop, daemon=True).start()

    # -- messages from phone / dashboard --
    def on_look(self, dx, dy, dt):
        self.look_acc[0] += dx
        self.look_acc[1] += dy
        if dt > 0:
            self.look_rate = [dx / dt, dy / dt]

    def notify(self, msg):
        self.outbox.append(msg)

    def set_mode(self, mode, why=""):
        if mode != self.mode:
            self.mode = mode
            if mode in ("DRIVE", "FLY"):
                CFG["vehicle_mode"] = mode
            self.notify({"t": "toast", "text": f"{mode} MODE" + (f" ({why})" if why else "")})
            self.buzz(0.5, 0.12)

    def buzz(self, amp, seconds):
        self.effect_amp = amp
        self.effect = time.time() + seconds

    def start_wizard(self):
        self.wizard = 0
        self.wizard_msg = WIZARD[0][1]
        self.notify({"t": "toast", "text": "Calibration started"})

    def wizard_next(self):
        if self.wizard is None:
            return
        jc = self.jcm.motion_device(CFG["motion"]["hand"])
        if not jc:
            self.wizard_msg = "No Joy-Con connected - connect the RIGHT Joy-Con and press A."
            return
        g = norm(jc.gravity)
        step = WIZARD[self.wizard][0]
        if step.endswith("neutral"):
            self.wizard_g0 = g
        else:
            ax = cross(self.wizard_g0, g)
            if math.sqrt(dot(ax, ax)) < math.sin(math.radians(15)):
                self.wizard_msg = "Not enough tilt detected - tilt further and press A again. " + WIZARD[self.wizard][1]
                self.buzz(0.8, 0.3)
                return
            key = {"steer_turn": "steer", "fly_pitch": "pitch", "fly_roll": "roll"}[step]
            CFG["cal"][key] = {"g0": self.wizard_g0, "axis": norm(ax), "side": jc.side}
        self.buzz(0.4, 0.08)
        self.wizard += 1
        if self.wizard >= len(WIZARD):
            self.wizard = None
            self.wizard_msg = ""
            save_config(CFG)
            self.neutral_override.clear()
            self.notify({"t": "toast", "text": "Calibration saved!"})
        else:
            self.wizard_msg = WIZARD[self.wizard][1]

    def recenter(self):
        self.notify({"t": "recenter"})
        jc = self.jcm.motion_device(CFG["motion"]["hand"])
        if jc and self.mode in ("DRIVE", "FLY"):
            keys = ["steer"] if self.mode == "DRIVE" else ["pitch", "roll"]
            for k in keys:
                if CFG["cal"].get(k):
                    self.neutral_override[k] = norm(jc.gravity)
            self.notify({"t": "toast", "text": "Controls re-centered"})
        else:
            self.notify({"t": "toast", "text": "View & safe zone re-centered"})
        self.buzz(0.3, 0.08)

    # -- helpers --
    def _tilt(self, key, jc, max_deg):
        cal = CFG["cal"].get(key)
        if not cal or not jc:
            return None
        c = dict(cal)
        if key in self.neutral_override:
            c["g0"] = self.neutral_override[key]
        return clamp(tilt_angle(c, jc.gravity) / max_deg)

    def _gestures(self, now):
        gcfg = CFG["gestures"]
        if not gcfg["enabled"] or self.mode != "FOOT" or self.wizard is not None:
            return
        for jc in self.jcm.all():
            side = jc.side
            st = self.gesture.get(side)
            if st is None:
                if jc.peak_accel > gcfg["punch_g"] and now > self.cooldown.get(side, 0):
                    self.gesture[side] = {"t0": now, "peak_g": jc.peak_gyro}
                continue
            st["peak_g"] = max(st["peak_g"], jc.peak_gyro)
            if now - st["t0"] < 0.07:
                continue
            del self.gesture[side]
            throw_ok = gcfg["throw_hand"] in (side, "ANY") or side == "PRO"
            if st["peak_g"] > gcfg["throw_dps"] and throw_ok:
                self.pulses["RT"] = now + 0.15          # throw equipped throwable / weapon
                self.last_gesture = "THROW"
                self.cooldown[side] = now + 0.8
                self.buzz(0.7, 0.12)
            else:
                self.pulses["B"] = now + 0.08           # melee attack
                self.last_gesture = "PUNCH"
                self.cooldown[side] = now + 0.3
                self.buzz(0.9, 0.07)
            self.notify({"t": "gesture", "name": self.last_gesture})

    # -- main loop, 125 Hz --
    def _loop(self):
        last = time.time()
        while True:
            time.sleep(0.008)
            now = time.time()
            dt = now - last
            last = now
            try:
                self._tick(now, dt)
            except Exception as e:  # never die
                print("[engine]", repr(e))
                time.sleep(0.5)

    def _tick(self, now, dt):
        devs = self.jcm.all()
        held = set()
        lstick = (0.0, 0.0)
        rstick = (0.0, 0.0)
        for jc in devs:
            held |= jc.buttons
            if jc.side in ("L", "PRO"):
                lstick = jc.lstick
            if jc.side in ("R", "PRO"):
                rstick = jc.rstick
        pp = self.phone_pad
        if now - pp["t"] < 0.3:
            held |= pp["buttons"]
            if math.hypot(*pp["ls"]) > math.hypot(*lstick):
                lstick = pp["ls"]
            if math.hypot(*pp["rs"]) > math.hypot(*rstick):
                rstick = pp["rs"]
        # combos (iPhone keeps Home/Capture for itself): - and + together = re-center,
        # both stick clicks together = next mode. These never reach the game.
        combo_recenter = {"MINUS", "PLUS"} <= held
        combo_mode = {"LS", "RS"} <= held
        if combo_recenter:
            held -= {"MINUS", "PLUS"}
            held.add("_RECENTER")
        if combo_mode:
            held -= {"LS", "RS"}
            held.add("_MODE")
        pressed = held - self.prev
        self.prev = held
        if "_RECENTER" in pressed:
            self.recenter()
        if "_MODE" in pressed:
            i = self.MODES.index(self.mode)
            self.set_mode(self.MODES[(i + 1) % 3], "sticks")

        # ---- system buttons (never sent to the game) ----
        if "HOME" in pressed:
            self.home_down = now
        if "HOME" in held and self.home_down and now - self.home_down > 1.5:
            self.home_down = None
            self.start_wizard()
        if "HOME" not in held and self.home_down:
            self.home_down = None
            i = self.MODES.index(self.mode)
            self.set_mode(self.MODES[(i + 1) % 3], "Home")
        if "CAPTURE" in pressed:
            self.recenter()

        # ---- calibration wizard swallows input ----
        if self.wizard is not None:
            if "A" in pressed:
                self.wizard_next()
            if "B" in pressed:
                self.wizard = None
                self.wizard_msg = ""
                self.notify({"t": "toast", "text": "Calibration cancelled"})
            self.pad.apply([], 0, 0, 0, 0, 0, 0)
            self._rumble(now, 0.0)
            return

        # ---- automatic on-foot <-> vehicle mode (GTA enter/exit = Y, Nintendo X) ----
        if CFG["auto_vehicle_mode"] and "X" in pressed:
            target = "FOOT" if self.mode != "FOOT" else CFG["vehicle_mode"]
            self.pending_mode = (target, now + (1.6 if target != "FOOT" else 0.4))
        if self.pending_mode and now >= self.pending_mode[1]:
            self.set_mode(self.pending_mode[0], "auto")
            self.pending_mode = None

        # ---- base mapping ----
        xb = {NINTENDO_TO_XBOX[b] for b in held if b in NINTENDO_TO_XBOX}
        lt = 1.0 if "ZL" in held else 0.0
        rt = 1.0 if "ZR" in held else 0.0
        lx, ly = lstick
        rx, ry = rstick
        mcfg = CFG["motion"]
        mjc = self.jcm.motion_device(mcfg["hand"])

        if self.mode == "FOOT":
            self._gestures(now)
            walk = self.phone["walk"] if now - self.phone["last"] < 0.5 and not self.phone["out"] else 0.0
            if math.hypot(lx, ly) < 0.15 and walk > 0:
                ly = walk
        elif self.mode == "DRIVE":
            steer = self._tilt("steer", mjc, mcfg["steer_max_deg"])
            if steer is None:
                steer = self._head_roll(now)
            if steer is not None and abs(lx) < 0.2:
                lx = shape(steer, mcfg["deadzone"])
        elif self.mode == "FLY":
            pitch = self._tilt("pitch", mjc, mcfg["pitch_max_deg"])
            roll = self._tilt("roll", mjc, mcfg["roll_max_deg"])
            if roll is None:
                roll = self._head_roll(now)
            if math.hypot(lx, ly) < 0.2:
                if pitch is not None:
                    ly = -shape(pitch, mcfg["deadzone"])   # pull back = stick down = nose up
                if roll is not None:
                    lx = shape(roll, mcfg["deadzone"])

        # gesture / jump pulses
        for b, until in list(self.pulses.items()):
            if now > until:
                del self.pulses[b]
            elif b == "RT":
                rt = 1.0
            else:
                xb.add(b)

        # ---- head look ----
        lcfg = CFG["look"]
        dx, dy = self.look_acc
        self.look_acc = [0.0, 0.0]
        if self.look_enabled and now - self.phone["last"] < 0.5:
            if lcfg["mode"] == "mouse":
                k = lcfg["counts_per_degree"]
                self.mouse.move(dx * k, -dy * k)
            elif lcfg["mode"] == "stick" and math.hypot(rx, ry) < 0.15:
                g = lcfg["stick_gain"]
                rx = clamp(self.look_rate[0] * g)
                ry = clamp(self.look_rate[1] * g)

        self.pad.apply(xb, lx, ly, rx, ry, lt, rt)
        self.out = {"buttons": sorted(xb), "lx": round(lx, 2), "ly": round(ly, 2), "rx": round(rx, 2),
                    "ry": round(ry, 2), "lt": lt, "rt": rt}
        self._rumble(now, rt)

    def _head_roll(self, now):
        """No Joy-Con motion available: tilting your head sideways steers / banks."""
        r = self.phone.get("roll")
        if r is None or now - self.phone["last"] > 0.5:
            return None
        return clamp(r / CFG["motion"].get("head_tilt_max_deg", 30.0))

    def _rumble(self, now, throttle):
        rc = CFG["rumble"]
        low, high = self.pad.rumble
        if rc["engine"] and self.mode == "DRIVE":
            low = max(low, 0.06 + 0.22 * throttle)
        elif rc["engine"] and self.mode == "FLY":
            high = max(high, 0.05 + 0.18 * throttle)
        if now < self.effect:
            low = max(low, self.effect_amp)
            high = max(high, self.effect_amp)
        if not rc["enabled"]:
            low = high = 0.0
        s = rc["strength"]
        self.rumble_out = (round(min(1.0, low * s), 2), round(min(1.0, high * s), 2))
        self.jcm.rumble_all(min(0.9, low * s), min(0.9, high * s))
        if max(self.pad.rumble) > 0.55:
            self.notify({"t": "vibrate", "ms": 40})


# ------------------------------------------------------- screen capture ---
class Capture:
    def __init__(self):
        self.frame = None
        self.seq = 0
        self.fps = 0.0
        self.error = None
        self.size = (0, 0)
        threading.Thread(target=self._loop, daemon=True).start()

    def _grabber(self):
        mon = CFG["stream"]["monitor"]
        try:
            import dxcam
            cam = dxcam.create(output_idx=mon, output_color="BGRA")
            if cam is None:
                raise RuntimeError("dxcam returned None")
            last = [None]
            for _ in range(20):  # make sure grabbing really works before committing to it
                last[0] = cam.grab()
                if last[0] is not None:
                    break
                time.sleep(0.05)
            print("[capture] using DXGI desktop duplication (dxcam)")

            def grab():
                f = cam.grab()
                if f is not None:
                    last[0] = f
                return last[0]
            return grab
        except Exception as e:
            print(f"[capture] dxcam unavailable ({e}); using mss")
            import mss
            import numpy as np
            sct = mss.mss()
            monitor = sct.monitors[min(mon + 1, len(sct.monitors) - 1)]

            def grab():
                shot = sct.grab(monitor)
                return np.asarray(shot)  # BGRA
            return grab

    def _loop(self):
        import numpy as np
        import simplejpeg
        from PIL import Image
        try:
            grab = self._grabber()
        except Exception as e:
            self.error = f"screen capture failed: {e}"
            print("[capture]", self.error)
            return
        count, t0 = 0, time.time()
        while True:
            sc = CFG["stream"]
            start = time.time()
            try:
                img = grab()
                if img is not None:
                    h, w = img.shape[:2]
                    tw = int(sc["width"])
                    if tw and w > tw:
                        th = int(h * tw / w) & ~1
                        img = np.asarray(Image.fromarray(img).resize((tw, th), Image.BILINEAR))
                    img = np.ascontiguousarray(img)
                    self.frame = simplejpeg.encode_jpeg(img, quality=int(sc["quality"]), colorspace="BGRA",
                                                        fastdct=True)
                    self.size = (img.shape[1], img.shape[0])
                    self.seq += 1
                    count += 1
                    self.error = None
            except Exception as e:
                self.error = f"capture: {e}"
                time.sleep(0.5)
            if time.time() - t0 >= 1.0:
                self.fps = count / (time.time() - t0)
                count, t0 = 0, time.time()
            wait = 1.0 / max(5, sc["fps"]) - (time.time() - start)
            if wait > 0:
                time.sleep(wait)


# ---------------------------------------------------------------- server ---
def local_ips():
    ips = set()
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ips.add(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    ips.discard("127.0.0.1")
    return sorted(ips)


def ensure_cert(ips):
    """Self-signed HTTPS cert - phones only give motion sensors to https pages."""
    cert_p, key_p = os.path.join(HERE, "cert.pem"), os.path.join(HERE, "key.pem")
    meta_p = os.path.join(HERE, "cert_ips.json")
    try:
        with open(meta_p) as f:
            if set(json.load(f)) >= set(ips) and os.path.exists(cert_p):
                return cert_p, key_p
    except (OSError, ValueError):
        pass
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Headset Bridge")])
    san = [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
    san += [x509.IPAddress(ipaddress.ip_address(ip)) for ip in ips]
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=3650))
            .add_extension(x509.SubjectAlternativeName(san), critical=False).sign(key, hashes.SHA256()))
    with open(key_p, "wb") as f:
        f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL,
                                  serialization.NoEncryption()))
    with open(cert_p, "wb") as f:
        f.write(cert.public_bytes(serialization.Encoding.PEM))
    with open(meta_p, "w") as f:
        json.dump(ips, f)
    return cert_p, key_p


class Server:
    def __init__(self, engine, cap, jcm, pad):
        self.engine, self.cap, self.jcm, self.pad = engine, cap, jcm, pad
        self.clients = {}  # ws -> {"role", "acked"}

    def status(self, detail=False):
        e = self.engine
        jcs = {jc.side: {"battery": jc.battery} for jc in self.jcm.all()}
        if time.time() - e.phone_pad["t"] < 0.5:
            jcs["PHONE"] = {"battery": "-", "name": e.phone_pad["id"]}
        st = {"t": "status", "mode": e.mode, "joycons": jcs, "wizard": e.wizard_msg,
              "fps": round(self.cap.fps, 1), "phones": sum(1 for c in self.clients.values() if c["role"] == "phone"),
              "errors": [x for x in (self.cap.error, self.pad.error, self.jcm.error) if x],
              "rumble": e.rumble_out}
        if detail:
            st["out"] = e.out
            st["config"] = CFG
            st["gesture"] = e.last_gesture
            mjc = self.jcm.motion_device(CFG["motion"]["hand"])
            st["tilt"] = {k: (round(e._tilt(k, mjc, 90) * 90, 1) if e._tilt(k, mjc, 90) is not None else None)
                          for k in ("steer", "pitch", "roll")}
            st["imu"] = ({"a": round(mjc.peak_accel, 2), "g": round(mjc.peak_gyro)} if mjc else None)
        return st

    async def ws_handler(self, request):
        ws = web.WebSocketResponse(heartbeat=5, max_msg_size=1 << 20)
        await ws.prepare(request)
        client = {"role": "phone", "acked": True, "seq": -1}
        self.clients[ws] = client
        try:
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    continue
                try:
                    m = json.loads(msg.data)
                except ValueError:
                    continue
                self.handle(client, m)
        finally:
            self.clients.pop(ws, None)
        return ws

    def handle(self, client, m):
        t = m.get("t")
        e = self.engine
        if t == "hello":
            client["role"] = m.get("role", "phone")
        elif t == "ack":
            client["acked"] = True
        elif t == "look":
            e.on_look(float(m.get("dx", 0)), float(m.get("dy", 0)), float(m.get("dt", 0.016)))
            e.phone["last"] = time.time()
        elif t == "body":
            roll = m.get("roll")
            e.phone.update(walk=float(m.get("walk", 0)), out=bool(m.get("out", False)), last=time.time(),
                           roll=float(roll) if isinstance(roll, (int, float)) else None)
        elif t == "pad":
            b = m.get("buttons") or []
            ls, rs = m.get("ls") or [0, 0], m.get("rs") or [0, 0]
            e.phone_pad.update(buttons={str(x) for x in b if str(x) in VALID_PAD}, t=time.time(),
                               ls=(clamp(float(ls[0])), clamp(float(ls[1]))),
                               rs=(clamp(float(rs[0])), clamp(float(rs[1]))), id=str(m.get("id", ""))[:60])
        elif t == "jump" and e.mode == "FOOT":
            e.pulses["X"] = time.time() + 0.1
            e.notify({"t": "gesture", "name": "JUMP"})
        elif t == "zone_warn":
            e.buzz(0.85, 0.25)
        elif t == "mode" and m.get("mode") in Engine.MODES:
            e.set_mode(m["mode"], "menu")
        elif t == "calibrate":
            e.start_wizard()
        elif t == "wizard_next":
            e.wizard_next()
        elif t == "recenter":
            e.recenter()
        elif t == "look_toggle":
            e.look_enabled = not e.look_enabled
            e.notify({"t": "toast", "text": "Head look " + ("ON" if e.look_enabled else "OFF")})
        elif t == "test_rumble":
            e.buzz(0.8, 0.5)
        elif t == "set" and isinstance(m.get("config"), dict):
            safe = {k: v for k, v in m["config"].items() if k in DEFAULTS and k not in ("cal", "port")}
            CFG.update(deep_merge({k: CFG[k] for k in safe}, safe))
            save_config(CFG)

    async def pump(self):
        """Send frames (one in flight per phone = lowest latency) and status."""
        last_status = 0.0
        while True:
            await asyncio.sleep(0.004)
            now = time.time()
            frame, seq = self.cap.frame, self.cap.seq
            msgs = []
            while self.engine.outbox:
                msgs.append(self.engine.outbox.popleft())
            send_status = now - last_status > 0.1
            if send_status:
                last_status = now
            for ws, c in list(self.clients.items()):
                try:
                    if c["role"] == "phone":
                        if frame and c["acked"] and c["seq"] != seq:
                            c["acked"] = False
                            c["seq"] = seq
                            await ws.send_bytes(frame)
                        for m in msgs:
                            await ws.send_str(json.dumps(m))
                    if send_status:
                        await ws.send_str(json.dumps(self.status(detail=c["role"] == "dash")))
                except (ConnectionResetError, RuntimeError):
                    self.clients.pop(ws, None)

    async def page(self, request):
        name = request.match_info.get("name") or "index.html"
        if name == "dashboard":
            name = "dashboard.html"
        path = os.path.join(WEB, os.path.basename(name))
        if not os.path.isfile(path):
            raise web.HTTPNotFound()
        resp = web.FileResponse(path)
        resp.headers["Cache-Control"] = "no-store"
        return resp


def main():
    print("=" * 64)
    print("  HEADSET BRIDGE  -  PC screen -> AR headset + Joy-Con motion controls")
    print("=" * 64)
    jcm = JoyConManager()
    pad = Pad()
    engine = Engine(jcm, pad, Mouse())
    cap = Capture()
    srv = Server(engine, cap, jcm, pad)

    ips = local_ips()
    cert, key = ensure_cert(ips)
    import ssl
    ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ctx.load_cert_chain(cert, key)

    app = web.Application()
    app.router.add_get("/ws", srv.ws_handler)
    app.router.add_get("/", srv.page)
    app.router.add_get("/{name}", srv.page)

    async def start_bg(app_):
        app_["pump"] = asyncio.create_task(srv.pump())

    app.on_startup.append(start_bg)
    port = CFG["port"]
    print()
    for ip in ips:
        url = f"https://{ip}:{port}/"
        print(f"  PHONE  ->  {url}")
        try:
            import qrcode
            q = qrcode.QRCode(border=1)
            q.add_data(url)
            q.print_ascii(invert=True)
        except Exception:
            pass
    print(f"  PC dashboard (calibrate, settings) -> https://localhost:{port}/dashboard")
    print("  The phone will warn the certificate is not trusted - tap Advanced -> Proceed.")
    print("  Joy-Cons: pair them in Windows Bluetooth settings; they connect automatically.")
    print()
    web.run_app(app, host="0.0.0.0", port=port, ssl_context=ctx, print=None, access_log=None)


if __name__ == "__main__":
    main()
