#!/usr/bin/env python3
"""
Mastermind Locker Game
----------------------
- MAX_ATTEMPTS set to 10
- Type 'b' in the terminal to print the current secret code
- After 10 failed attempts, show "Failed game" + reveal code on OLEDs, then auto-start a new game
- Diagnostics mode: hold BOTH buttons for ~2s at boot
- Maintenance override: hold SELECT for 5s to unlock/relock
"""

import time, random, sys, select
from typing import List, Tuple, Optional

import RPi.GPIO as GPIO
import busio, board
from PIL import Image, ImageDraw, ImageFont
from adafruit_tcs34725 import TCS34725
import adafruit_ssd1306
from adafruit_tca9548a import TCA9548A

# ======= CONFIG =========
CONFIG = {
    "BTN_SELECT": 24,
    "BTN_RESET": 23,
    "LED_RIGHT_POS": [26, 16, 20, 21],     #green
    "LED_RIGHT_COLOR": [10, 9, 27, 17],    #yellow

    "LOCK_DRIVER": "SERVO",

    "SERVO_PIN": 18,            # BCM pin
    "SERVO_FREQ": 50,           # Hz
    "OPEN_ANGLE": 90,           # degrees
    "CLOSED_ANGLE": 0,          # degrees
    "UNLOCK_SECONDS": 3.0,      # how long to keep it open before auto-closing

    "RELAY_PIN": 12,            # BCM pin controlling a relay or motor driver

    "COLORS": ["RED", "BLUE", "GREEN", "YELLOW"],
    "CODE_LENGTH": 4,
    "ALLOW_DUPLICATES": True,
    "MAX_ATTEMPTS": 10,

    # (tweak for lighting)
    "MIN_CLEAR": 1500,

    # UI
    "HISTORY_LINES": 6,
    "DEBOUNCE_MS": 120,
}

# ===== Utilities ========

def now() -> float:
    return time.monotonic()

def kbd_line() -> Optional[str]:
    """Return a line from stdin if available (non-blocking), else None.
    User types a key and presses Enter."""
    try:
        if select.select([sys.stdin], [], [], 0)[0]:
            return sys.stdin.readline().strip()
    except Exception:
        pass
    return None

class DebouncedButton:
  
    def __init__(self, pin: int, active_low: bool = True, pull_up: bool = True, debounce_ms: int = 120):
        self.pin = pin
        self.active_low = active_low
        self.debounce_s = debounce_ms / 1000
        self._last_change = now()
        self._pressed_edge_seen = False   
        GPIO.setup(pin, GPIO.IN, pull_up_down=GPIO.PUD_UP if pull_up else GPIO.PUD_OFF)
        cur = self.raw()
        self._last_state = cur
        self._stable_state = cur

    def raw(self) -> bool:
        val = GPIO.input(self.pin)
        return (val == GPIO.LOW) if self.active_low else (val == GPIO.HIGH)

    def _update(self):
        state = self.raw()
        t = now()
       
        if state != self._last_state:
         
            self._last_state = state
            self._last_change = t
        
        if (t - self._last_change) >= self.debounce_s:
            if state != self._stable_state:
                self._stable_state = state
                if state:  
                    self._pressed_edge_seen = True

    def pressed(self) -> bool:
        self._update()
        if self._pressed_edge_seen:
            self._pressed_edge_seen = False
            return True
        return False

    def is_held(self, hold_s: float) -> bool:
        self._update()
        
        return self._stable_state and (now() - self._last_change) >= hold_s

class Servo:
    def __init__(self, pin: int, freq: int = 50):
        GPIO.setup(pin, GPIO.OUT)
        self.pwm = GPIO.PWM(pin, freq)
        self.pwm.start(0)
        self.freq = freq

    def angle_to_dc(self, angle: float) -> float:
        # 0°->0.5ms, 180d->2.5ms @50Hz => duty% = pulse_ms / 20ms * 100
        pulse_min, pulse_max = 0.5, 2.5
        angle = max(0.0, min(180.0, angle))
        pulse = pulse_min + (pulse_max - pulse_min) * (angle / 180.0)
        return pulse / (1000.0 / self.freq) * 100.0

    def write(self, angle: float):
        self.pwm.ChangeDutyCycle(self.angle_to_dc(angle))
        time.sleep(0.35)  # settle
        self.pwm.ChangeDutyCycle(0)

    def stop(self):
        self.pwm.stop()

# ====== Hardware =========

GPIO.setmode(GPIO.BCM)

BTN_SELECT = DebouncedButton(CONFIG["BTN_SELECT"], debounce_ms=CONFIG["DEBOUNCE_MS"])
BTN_RESET  = DebouncedButton(CONFIG["BTN_RESET"],  debounce_ms=CONFIG["DEBOUNCE_MS"])

for pin in CONFIG["LED_RIGHT_POS"] + CONFIG["LED_RIGHT_COLOR"]:
    GPIO.setup(pin, GPIO.OUT)
    GPIO.output(pin, GPIO.LOW)

# Actuator init
SERVO = None
if CONFIG["LOCK_DRIVER"].upper() == "SERVO":
    SERVO = Servo(CONFIG["SERVO_PIN"], CONFIG["SERVO_FREQ"])
    SERVO.write(CONFIG["CLOSED_ANGLE"])  # ensure locked at start
else:
    GPIO.setup(CONFIG["RELAY_PIN"], GPIO.OUT)
    GPIO.output(CONFIG["RELAY_PIN"], GPIO.LOW)

# I2C: mux, 4 sensors, 2 OLEDs
i2c = busio.I2C(board.SCL, board.SDA)
tca = TCA9548A(i2c)

# Sensors on channels 0..3
sensors: List[TCS34725] = []
for ch in range(4):
    s = TCS34725(tca[ch])
    s.integration_time = 50
    s.gain = 16
    sensors.append(s)
    time.sleep(0.05)

# OLEDs on channels 4 (current) and 5 (history)
oled_current = adafruit_ssd1306.SSD1306_I2C(128, 64, tca[4])
oled_history = adafruit_ssd1306.SSD1306_I2C(128, 64, tca[5])
for oled in (oled_current, oled_history):
    oled.fill(0)
    oled.show()

font = ImageFont.load_default()

# OLED de-flicker cache
_last_text = {"cur": None, "hist": None}

# ===== Game Logic =======

COLORS = CONFIG["COLORS"]

def _render_text(text: str, width: int, height: int):
    image = Image.new("1", (width, height))
    draw = ImageDraw.Draw(image)
    draw.text((0, 0), text, font=font, fill=255)
    return image

def show(oled, text: str):
    image = _render_text(text, oled.width, oled.height)
    oled.image(image)
    oled.show()

def show_cached(oled, key: str, text: str):
    if _last_text.get(key) != text:
        _last_text[key] = text
        show(oled, text)

def show_led(right_pos: int, right_color: int):
    # Clear
    for pin in CONFIG["LED_RIGHT_POS"] + CONFIG["LED_RIGHT_COLOR"]:
        GPIO.output(pin, GPIO.LOW)
    # Light up counts
    for i in range(min(right_pos, 4)):
        GPIO.output(CONFIG["LED_RIGHT_POS"][i], GPIO.HIGH)
    for i in range(min(right_color, 4)):
        GPIO.output(CONFIG["LED_RIGHT_COLOR"][i], GPIO.HIGH)

def get_color_name(r: int, g: int, b: int, c: int) -> str:
    if c == 0:
        return "UNKNOWN"
    rn, gn, bn = r / c, g / c, b / c
    if c < CONFIG["MIN_CLEAR"]:
        return "BLACK"
    # Primary checks
    if rn > 0.4 and rn > gn * 1.2 and rn > bn * 1.2:
        return "RED"
    if gn > 0.4 and gn > rn * 1.2 and gn > bn * 1.2:
        return "GREEN"
    if bn > 0.4 and bn > rn * 1.2 and bn > gn * 1.2:
        return "BLUE"
    # Yellow check
    if rn > 0.35 and gn > 0.35 and bn < 0.25:
        return "YELLOW"
    return "UNKNOWN"

def read_row_colors(last: List[str]) -> List[str]:
    new_colors: List[str] = []
    for i, sensor in enumerate(sensors):
        try:
            r, g, b, c = sensor.color_raw
            cname = get_color_name(r, g, b, c)
            new_colors.append(cname if cname not in ("UNKNOWN", "BLACK") else last[i])
        except Exception:
            # keep previous if read fails
            new_colors.append(last[i])
    return new_colors

def make_code() -> List[str]:
    if CONFIG["ALLOW_DUPLICATES"]:
        return [random.choice(COLORS) for _ in range(CONFIG["CODE_LENGTH"])]
    else:
        return random.sample(COLORS, CONFIG["CODE_LENGTH"])

def score(guess: List[str], code: List[str]) -> Tuple[int, int]:
    right_pos = sum(g == c for g, c in zip(guess, code))
    right_color = sum(min(guess.count(col), code.count(col)) for col in set(code)) - right_pos
    return right_pos, right_color

history: List[Tuple[List[str], int, int]] = []

def refresh_history():
    lines = []
    start_idx = max(0, len(history) - CONFIG["HISTORY_LINES"])
    for i, (g, rp, rc) in enumerate(history[start_idx:], start=start_idx + 1):
        lines.append(f"{i:02d}: {' '.join(g)}  ({rp}+{rc})")
    show_cached(oled_history, "hist", "Mastermind\n" + "\n".join(lines))

def set_all_feedback_off():
    for pin in CONFIG["LED_RIGHT_POS"] + CONFIG["LED_RIGHT_COLOR"]:
        GPIO.output(pin, GPIO.LOW)

# ===== Lock Control =====

def unlock_then_relock():
    show_cached(oled_current, "cur", "UNLOCKED!\nOpening door…")
    if CONFIG["LOCK_DRIVER"].upper() == "SERVO":
        SERVO.write(CONFIG["OPEN_ANGLE"])
        time.sleep(CONFIG["UNLOCK_SECONDS"])
        SERVO.write(CONFIG["CLOSED_ANGLE"])
    else:
        GPIO.output(CONFIG["RELAY_PIN"], GPIO.HIGH)
        time.sleep(CONFIG["UNLOCK_SECONDS"])
        GPIO.output(CONFIG["RELAY_PIN"], GPIO.LOW)

# ======= Main App =======

def diagnostics():
    """Interactive hardware check for buttons, OLEDs, and LEDs.
    Hold BOTH buttons at boot for ~2s to enter this mode.
    Press RESET to exit.
    """
    show(oled_current, "Diagnostics\nPress SELECT/RESET\nLEDs will chase…")

    # LED chase
    for _ in range(2):
        for pin in CONFIG["LED_RIGHT_POS"] + CONFIG["LED_RIGHT_COLOR"]:
            GPIO.output(pin, GPIO.HIGH); time.sleep(0.05); GPIO.output(pin, GPIO.LOW)

    # Button/OLED live view
    while True:
        sel = BTN_SELECT.raw()
        rst = BTN_RESET.raw()
        show_cached(oled_history, "hist",
                    f"BTN live\nSELECT: {'DOWN' if sel else 'UP'}\nRESET: {'DOWN' if rst else 'UP'}\nDebounce: {CONFIG['DEBOUNCE_MS']}ms")
        # Mirror to feedback LEDs: SELECT -> green bar, RESET -> yellow bar
        for pin in CONFIG["LED_RIGHT_POS"]:
            GPIO.output(pin, GPIO.HIGH if sel else GPIO.LOW)
        for pin in CONFIG["LED_RIGHT_COLOR"]:
            GPIO.output(pin, GPIO.HIGH if rst else GPIO.LOW)
        if BTN_RESET.pressed():
            set_all_feedback_off()
            show(oled_current, "Exit diagnostics")
            time.sleep(0.4)
            return
        time.sleep(0.05)

def game_loop():
    """Single game session. Auto-restarts inside after 10 attempts with reveal."""
    global history
    set_all_feedback_off()

    # initialize a new code
    code = make_code()
    print("Secret code:", code)

    history = []
    attempt = 1
    last_colors = ["BLACK"] * CONFIG["CODE_LENGTH"]

    show_cached(oled_current, "cur", "New game started\nPlace 4 colors\nPress SELECT")
    refresh_history()

    while True:
        # keyboard helper: type 'b' + Enter to print the code
        line = kbd_line()
        if line and line.lower() == 'b':
            print("Secret code:", code)

        # buttons
        if BTN_RESET.pressed():
            show(oled_current, "Resetting…")
            return  # break to outer loop to start a fresh game

        # Maintenance override (hold SELECT 5s)
        if BTN_SELECT.is_held(5.0):
            show(oled_current, "MAINTENANCE OVERRIDE\nUnlocking…")
            unlock_then_relock()
            # cooldown to avoid retrigger
            time.sleep(1.0)

        # Read current colors
        colors_now = read_row_colors(last_colors)
        if colors_now != last_colors:
            last_colors = colors_now
        show_cached(oled_current, "cur", f"Attempt {attempt}/{CONFIG['MAX_ATTEMPTS']}\n" + " ".join(last_colors))

        # Submit guess
        if BTN_SELECT.pressed():
            guess = list(last_colors)

            # Validate guess (no UNKNOWN/BLACK)
            if any(c in ("UNKNOWN", "BLACK") for c in guess):
                show(oled_current, "Unstable colors\nTry again")
                time.sleep(0.6)
                continue

            rp, rc = score(guess, code)
            history.append((guess, rp, rc))
            refresh_history()
            show_led(rp, rc)

            msg = f"{' '.join(guess)} -> {rp}+{rc}"
            print(msg)
            show(oled_current, msg)

            # Win condition
            if rp == CONFIG["CODE_LENGTH"]:
                # little LED chaser celebration
                set_all_feedback_off()
                for _ in range(3):
                    for pin in CONFIG["LED_RIGHT_POS"]:
                        GPIO.output(pin, GPIO.HIGH); time.sleep(0.05); GPIO.output(pin, GPIO.LOW)
                    for pin in CONFIG["LED_RIGHT_COLOR"]:
                        GPIO.output(pin, GPIO.HIGH); time.sleep(0.05); GPIO.output(pin, GPIO.LOW)
                set_all_feedback_off()
                show(oled_history, "You won! 🎉")
                unlock_then_relock()
                time.sleep(0.8)
                return  # back to main loop to start a fresh game

            # attempt management
            attempt += 1
            if attempt > CONFIG["MAX_ATTEMPTS"]:
                # Reveal code and auto-start a new game after short delay
                set_all_feedback_off()
                revealed = " ".join(code)
                show(oled_history, f"Failed game!\nCode: {revealed}")
                show(oled_current, f"Out of attempts!\nCode: {revealed}\nNew game…")
                print("Out of attempts. Correct code was:", code)
                time.sleep(2.0)

                # Start new round: reset state and generate new code
                history = []
                refresh_history()
                code = make_code()
                print("New secret code:", code)
                attempt = 1
                last_colors = ["BLACK"] * CONFIG["CODE_LENGTH"]
                show(oled_current, "New game started\nPlace 4 colors\nPress SELECT")

        time.sleep(0.08)

def main():
    try:
        # Enter diagnostics only if BOTH buttons are held continuously for ~2s at startup
        boot_window_s = 2.0
        start = now()
        entered_diag = False
        while now() - start < boot_window_s:
            if BTN_SELECT.raw() and BTN_RESET.raw():
                hold_start = now()
                while BTN_SELECT.raw() and BTN_RESET.raw():
                    if now() - hold_start >= 2.0:
                        diagnostics()
                        entered_diag = True
                        break
                    time.sleep(0.02)
                break
            time.sleep(0.02)

        # continuous play
        if not entered_diag:
            show(oled_current, "Mastermind\nStarting…")
            time.sleep(0.4)

        while True:
            game_loop()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            set_all_feedback_off()
        except Exception:
            pass
        if SERVO is not None:
            try:
                SERVO.write(CONFIG["CLOSED_ANGLE"])
                SERVO.stop()
            except Exception:
                pass
        if CONFIG["LOCK_DRIVER"].upper() != "SERVO":
            try:
                GPIO.output(CONFIG["RELAY_PIN"], GPIO.LOW)
            except Exception:
                pass
        GPIO.cleanup()
        print("GPIO cleaned up. Bye.")

if __name__ == "__main__":
    main()
