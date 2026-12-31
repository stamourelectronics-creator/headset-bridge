"""
Minimal Nintendo Joy-Con / Pro Controller driver over Bluetooth HID.

- Reads buttons, sticks and the 6-axis motion sensor (accelerometer + gyro) at ~60 Hz
- Sends HD Rumble (vibration) back to the controller

Protocol reference: dekuNukem/Nintendo_Switch_Reverse_Engineering (public docs).
Pair the Joy-Cons to Windows in Bluetooth settings first. Do NOT run BetterJoy /
other Joy-Con drivers at the same time - only one program can own the controller.
"""
import math
import threading
import time

try:
    import hid  # pip install hidapi
except ImportError:  # pragma: no cover
    hid = None

NINTENDO_VID = 0x057E
PID_JOYCON_L = 0x2006
PID_JOYCON_R = 0x2007
PID_PRO = 0x2009

ACC_G_PER_LSB = 0.000244     # +-8 G range
GYRO_DPS_PER_LSB = 0.06103   # +-2000 deg/s range

NEUTRAL_RUMBLE = [0x00, 0x01, 0x40, 0x40]

# button bit -> name, per byte of input report 0x30
RIGHT_BYTE = {0x01: "Y", 0x02: "X", 0x04: "B", 0x08: "A", 0x10: "SR_R", 0x20: "SL_R", 0x40: "R", 0x80: "ZR"}
SHARED_BYTE = {0x01: "MINUS", 0x02: "PLUS", 0x04: "RS", 0x08: "LS", 0x10: "HOME", 0x20: "CAPTURE"}
LEFT_BYTE = {0x01: "DOWN", 0x02: "UP", 0x04: "RIGHT", 0x08: "LEFT", 0x10: "SR_L", 0x20: "SL_L", 0x40: "L", 0x80: "ZL"}


def _clamp(v, lo, hi):
    return lo if v < lo else hi if v > hi else v


def _encode_amp(amp):
    """Amplitude 0..1 -> Joy-Con HD rumble amplitude code (0..0xC8)."""
    if amp <= 0.0:
        return 0
    base = math.log2(amp * 1000.0) * 32.0 - 0x60
    if amp < 0.117:
        code = base / (5.0 - amp * amp) - 1.0
    elif amp < 0.23:
        code = base - 0x5C
    else:
        code = base * 2.0 - 0xF6
    return int(_clamp(round(code), 0, 0xC8))


def encode_rumble(low_amp, high_amp, low_freq=160.0, high_freq=320.0):
    """Build the 4-byte rumble block for one side of the controller."""
    if low_amp <= 0.005 and high_amp <= 0.005:
        return list(NEUTRAL_RUMBLE)
    hf = _clamp(high_freq, 81.75, 1252.5)
    lf = _clamp(low_freq, 40.9, 626.2)
    hf_enc = int((round(32.0 * math.log2(hf * 0.1)) - 0x60) * 4)
    lf_enc = int(round(32.0 * math.log2(lf * 0.1)) - 0x40)
    hf_amp = _encode_amp(_clamp(high_amp, 0, 1)) & 0xFE
    lf_amp = int(round(_encode_amp(_clamp(low_amp, 0, 1)) * 0.5))
    parity = lf_amp % 2
    if parity:
        lf_amp -= 1
    lf_amp = (lf_amp >> 1) + 0x40
    if parity:
        lf_amp |= 0x8000
    return [
        hf_enc & 0xFF,
        ((hf_enc >> 8) & 0xFF) + hf_amp,
        (((lf_amp >> 8) & 0xFF) + lf_enc) & 0xFF,
        lf_amp & 0xFF,
    ]


class Stick:
    """Self-calibrating 12-bit stick -> -1..1 floats."""

    def __init__(self):
        self.center = None
        self.range = [1100.0, 1100.0]

    def update(self, raw_x, raw_y):
        if self.center is None:
            self.center = [raw_x, raw_y]
        x = raw_x - self.center[0]
        y = raw_y - self.center[1]
        self.range[0] = max(self.range[0], abs(x))
        self.range[1] = max(self.range[1], abs(y))
        fx = _clamp(x / self.range[0], -1, 1)
        fy = _clamp(y / self.range[1], -1, 1)
        mag = math.hypot(fx, fy)
        dz = 0.12
        if mag < dz:
            return 0.0, 0.0
        scale = min(1.0, (mag - dz) / (1 - dz)) / mag
        return fx * scale, fy * scale


class JoyCon:
    def __init__(self, info):
        self.path = info["path"]
        self.pid = info["product_id"]
        self.side = {PID_JOYCON_L: "L", PID_JOYCON_R: "R", PID_PRO: "PRO"}[self.pid]
        self.dev = hid.device()
        self.dev.open_path(self.path)
        self.counter = 0
        self.write_lock = threading.Lock()
        self.alive = True

        self.buttons = set()
        self.lstick = (0.0, 0.0)
        self.rstick = (0.0, 0.0)
        self._ls = Stick()
        self._rs = Stick()
        self.accel = (0.0, 0.0, 1.0)      # G, latest sample
        self.gyro = (0.0, 0.0, 0.0)       # deg/s, latest sample
        self.peak_accel = 1.0             # max |accel| in latest report (G)
        self.peak_gyro = 0.0              # max |gyro| in latest report (deg/s)
        self.gravity = [0.0, 0.0, 1.0]    # low-passed accel = tilt
        self.last_report = time.time()
        self.battery = 0

        self._rumble = list(NEUTRAL_RUMBLE)
        self._rumble_dirty = True

        self._setup()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    # --- low level -------------------------------------------------------
    def _send(self, report_id, payload):
        with self.write_lock:
            r = self._rumble
            pkt = [report_id, self.counter & 0x0F] + r + r + list(payload)
            pkt += [0] * (49 - len(pkt))
            self.counter += 1
            try:
                self.dev.write(pkt)
            except OSError:
                self.alive = False

    def _subcmd(self, cmd, data=()):
        self._send(0x01, [cmd] + list(data))
        time.sleep(0.05)

    def _setup(self):
        self._subcmd(0x40, [0x01])    # enable IMU
        self._subcmd(0x48, [0x01])    # enable vibration
        self._subcmd(0x03, [0x30])    # full input report mode, 60 Hz
        lights = {"L": 0x01, "R": 0x01, "PRO": 0x01}[self.side]
        self._subcmd(0x30, [lights])  # player 1 light

    # --- public ----------------------------------------------------------
    def set_rumble(self, low_amp, high_amp):
        block = encode_rumble(low_amp, high_amp)
        if block != self._rumble:
            self._rumble = block
            self._rumble_dirty = True

    def close(self):
        self.alive = False
        try:
            self.set_rumble(0, 0)
            self._send(0x10, [])
            self.dev.close()
        except Exception:
            pass

    # --- reader loop -----------------------------------------------------
    def _loop(self):
        last_rumble_send = 0.0
        while self.alive:
            try:
                data = self.dev.read(64, 50)
            except OSError:
                self.alive = False
                break
            now = time.time()
            if data and data[0] == 0x30 and len(data) >= 49:
                self._parse(data)
                self.last_report = now
            elif now - self.last_report > 3.0:
                self.alive = False  # disconnected / asleep
                break
            # keep rumble fresh (~30 Hz while active, once when it stops)
            if self._rumble_dirty or (self._rumble != NEUTRAL_RUMBLE and now - last_rumble_send > 0.033):
                self._send(0x10, [])
                self._rumble_dirty = False
                last_rumble_send = now

    def _parse(self, d):
        self.battery = d[2] >> 4
        btn = set()
        for byte, table in ((d[3], RIGHT_BYTE), (d[4], SHARED_BYTE), (d[5], LEFT_BYTE)):
            for bit, name in table.items():
                if byte & bit:
                    btn.add(name)
        self.buttons = btn

        def stick(o):
            return d[o] | ((d[o + 1] & 0x0F) << 8), (d[o + 1] >> 4) | (d[o + 2] << 4)

        if self.side in ("L", "PRO"):
            self.lstick = self._ls.update(*stick(6))
        if self.side in ("R", "PRO"):
            self.rstick = self._rs.update(*stick(9))

        peak_a = 0.0
        peak_g = 0.0
        for i in range(3):
            o = 13 + i * 12
            vals = []
            for k in range(6):
                v = d[o + k * 2] | (d[o + k * 2 + 1] << 8)
                if v >= 0x8000:
                    v -= 0x10000
                vals.append(v)
            a = (vals[0] * ACC_G_PER_LSB, vals[1] * ACC_G_PER_LSB, vals[2] * ACC_G_PER_LSB)
            g = (vals[3] * GYRO_DPS_PER_LSB, vals[4] * GYRO_DPS_PER_LSB, vals[5] * GYRO_DPS_PER_LSB)
            peak_a = max(peak_a, math.sqrt(a[0] ** 2 + a[1] ** 2 + a[2] ** 2))
            peak_g = max(peak_g, math.sqrt(g[0] ** 2 + g[1] ** 2 + g[2] ** 2))
            # gravity low-pass (ignore violent samples so swings don't skew tilt)
            amag = math.sqrt(a[0] ** 2 + a[1] ** 2 + a[2] ** 2)
            k = 0.08 if 0.7 < amag < 1.3 else 0.01
            self.gravity = [self.gravity[j] * (1 - k) + a[j] * k for j in range(3)]
            self.accel, self.gyro = a, g
        self.peak_accel = peak_a
        self.peak_gyro = peak_g


class JoyConManager:
    """Finds and keeps track of connected Joy-Cons / Pro Controllers."""

    def __init__(self):
        self.devices = {}  # side -> JoyCon
        self.lock = threading.Lock()
        self.error = None
        if hid is None:
            self.error = "hidapi not installed (pip install hidapi)"
            return
        threading.Thread(target=self._scan_loop, daemon=True).start()

    def _scan_loop(self):
        while True:
            try:
                self._scan()
            except Exception as e:  # keep scanning no matter what
                self.error = str(e)
            time.sleep(2.0)

    def _scan(self):
        with self.lock:
            for side, jc in list(self.devices.items()):
                if not jc.alive:
                    jc.close()
                    del self.devices[side]
                    print(f"[joycon] {side} disconnected")
        seen = set()
        for info in hid.enumerate(NINTENDO_VID, 0):
            pid = info.get("product_id")
            if pid not in (PID_JOYCON_L, PID_JOYCON_R, PID_PRO) or info["path"] in seen:
                continue
            seen.add(info["path"])
            side = {PID_JOYCON_L: "L", PID_JOYCON_R: "R", PID_PRO: "PRO"}[pid]
            with self.lock:
                if side in self.devices:
                    continue
            try:
                jc = JoyCon(info)
            except Exception as e:
                self.error = f"could not open {side}: {e}"
                continue
            with self.lock:
                self.devices[side] = jc
            print(f"[joycon] {side} connected")
            self.error = None

    def get(self, side):
        with self.lock:
            return self.devices.get(side)

    def connected(self):
        with self.lock:
            return sorted(self.devices.keys())

    def all(self):
        with self.lock:
            return list(self.devices.values())

    def motion_device(self, prefer="R"):
        """The controller used for steering / flight-stick tilt."""
        for side in (prefer, "PRO", "R", "L"):
            jc = self.get(side)
            if jc:
                return jc
        return None

    def rumble_all(self, low, high):
        for jc in self.all():
            jc.set_rumble(low, high)
