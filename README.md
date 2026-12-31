# Headset Bridge

Play GTA V (or any PC game) in a slide-in phone AR/VR headset, with Joy-Con motion controls.

**Website and setup guide:** https://stamourelectronics-creator.github.io/headset-bridge/

## What it does

- Streams your PC screen to the phone in the headset in stereo (side-by-side), with mirror and flip options for reflector-type AR headsets
- Head tracking from the phone's gyroscope moves the in-game camera (1:1 mouse look)
- Real-life steps make your character walk. Choose walk-in-place, or room-scale with a red safe zone
- Joy-Cons become a virtual Xbox 360 controller (through ViGEmBus), mapped by button position
- Motion gestures: a real punch triggers melee, an overhand throw throws, a real jump jumps
- Driving: hold the right Joy-Con like a steering wheel and turn it to steer. ZR is gas, ZL is brake
- Flying: hold the right Joy-Con like a flight stick. Pull back for nose up, tilt to bank
- Get in a vehicle (`X`) and driving controls switch on by themselves; get out and you're back on foot
- Rumble: GTA's rumble goes to the Joy-Cons, plus engine rumble that grows with the throttle and a buzz when a punch or throw lands. The phone vibrates for big hits and safe-zone warnings

## Quick start

1. Install [Python 3.11+](https://www.python.org/downloads/) and tick **Add python.exe to PATH**.
2. Download this repo (**Code → Download ZIP**), unzip it, and run `pc/START.bat`.
3. Pair both Joy-Cons in Windows Bluetooth settings. Close BetterJoy or Steam Input first.
4. In GTA V: Screen Type **Windowed Borderless**, and set the in-vehicle camera to first person once.
5. On the phone, on the same Wi-Fi: open the address or QR code shown in the PC window, then tap **Start headset view**.
6. Hold `Home` for 2 seconds to calibrate the steering and flight-stick tilt.

PC dashboard: `https://localhost:8443/dashboard`

**PC without Bluetooth:** pair the Joy-Cons to the phone instead. The headset page passes their buttons and sticks to the PC. Motion and rumble need the Joy-Cons on the PC (a USB Bluetooth adapter). Without that, head tilt steers cars and banks planes.

## Layout

```
docs/          GitHub Pages site (setup guide + connect box)
pc/bridge.py   PC program: HTTPS/WebSocket server, screen capture, virtual pad, gestures, modes, rumble
pc/joycon.py   Joy-Con / Pro Controller Bluetooth HID driver (buttons, sticks, IMU, HD rumble)
pc/web/        Phone viewer (index.html) and PC dashboard (dashboard.html), served by bridge.py
```

## Limits

- The safe zone is dead-reckoned from steps and the gyroscope. It can't see obstacles and it drifts. Clear your space.
- Physics are GTA's own. This tool makes the controls physical; it doesn't change the game.
- Use story mode. The tool only sends standard controller and mouse input, but GTA Online's rules can change.

Not affiliated with Rockstar Games or Nintendo.
