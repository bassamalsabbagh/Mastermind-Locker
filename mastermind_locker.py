import time
import random
import sys
from typing import List, Tuple

import RPi.GPIO as GPIO
import busio
import board
from PIL import Image, ImageDraw, ImageFont

from adafruit_tcs34725 import TCS34725
import adafruit_ssd1306
from adafruit_tca9548a import TCA9548A
from adafruit_bus_device.i2c_device import I2CDevice

# ========================
# ======= CONFIG =========
# ========================
CONFIG = {
    "BTN_SELECT": 24,
    "BTN_RESET": 23,
    "LED_RIGHT_POS": [26, 16, 20, 21],     # 4 LEDs: correct color in correct position
    "LED_RIGHT_COLOR": [10, 9, 27, 17],    # 4 LEDs: correct color, wrong position

    # Actuator type: "SERVO" or "RELAY"
    "LOCK_DRIVER": "SERVO",

    # SERVO settings (used if LOCK_DRIVER == "SERVO")
    "SERVO_PIN": 18,            # BCM pin, hardware PWM capable
    "SERVO_FREQ": 50,           # Hz
    "OPEN_ANGLE": 90,           # degrees
    "CLOSED_ANGLE": 0,          # degrees
    "UNLOCK_SECONDS": 3.0,      # how long to keep it open before auto-closing

    # RELAY settings (used if LOCK_DRIVER == "RELAY")
    "RELAY_PIN": 12,            # BCM pin controlling a relay or motor driver

    # Game settings
    "COLORS": ["RED", "BLUE", "GREEN", "YELLOW"],
    "CODE_LENGTH": 4,
    "ALLOW_DUPLICATES": True,
    "MAX_ATTEMPTS": 12,
    "LOCKOUT_SECONDS": 30,

    # Sensor heuristics (tweak for your lighting)
    "MIN_CLEAR": 1500,
    "MAX_CLEAR_NONWHITE": 15000,

    # UI
    "HISTORY_LINES": 6,
    "DEBOUNCE_MS": 120,
}

# ========================
# ===== Utilities ========
# ========================

def now() -> float:
    return time.monotonic()

class DebouncedButton:
    def __init__(self, pin: int, active_low: bool = True, pull_up: bool = True, debounce_ms: int = 120):
        self.pin = pin
        self.active_low = active_low
        self.debounce_s = debounce_ms / 1000
        self._last_state = False
        self._last_change = now()
        GPIO.setup(pin, GPIO.IN, pull_up_down=GPIO.PUD_UP if pull_up else GPIO.PUD_OFF)

    def raw(self) -> bool:
        val = GPIO.input(self.pin)
        return (val == GPIO.LOW) if self.active_low else (val == GPIO.HIGH)

    def pressed(self) -> bool:
        state = self.raw()
        t = now()
        if state != self._last_state and (t - self._last_change) >= self.debounce_s:
            self._last_state = state
            self._last_change = t
            return state
        return False

    def is_held(self, hold_s: float) -> bool:
        """True if currently pressed and held for >= hold_s."""
        if not self.raw():
            return False
        return (now() - self._last_change) >= hold_s

# Servo helper
class Servo:
    def __init__(self, pin: int, freq: int = 50):
        GPIO.setup(pin, GPIO.OUT)
        self.pwm = GPIO.PWM(pin, freq)
        self.pwm.start(0)
        self.freq = freq

    def angle_to_dc(self, angle: float) -> float:
        # 0°->0.5ms, 180°->2.5ms @50Hz => duty% = pulse_ms / 20ms * 100
        pulse_min, pulse_max = 0.5, 2.5
        pulse = pulse_min + (pulse_max - pulse_min) * max(0.0, min(1.0, angle / 180.0))
        return pulse / (1000.0 / self.freq) * 100.0

    def write(self, angle: float):
        dc = self.angle_to_dc(angle)
        self.pwm.ChangeDutyCycle(dc)
        # small settle time
        time.sleep(0.35)
        self.pwm.ChangeDutyCycle(0)

    def stop(self):
        self.pwm.stop()

# ========================
# ====== Hardware =========
# ========================
GPIO.setmode(GPIO.BCM)

BTN_SELECT = DebouncedButton(CONFIG["BTN_SELECT"], debounce_ms=CONFIG["DEBOUNCE_MS"])
BTN_RESET  = DebouncedButton(CONFIG["BTN_RESET"], debounce_ms=CONFIG["DEBOUNCE_MS"])

for pin in CONFIG["LED_RIGHT_POS"] + CONFIG["LED_RIGHT_COLOR"]:
    GPIO.setup(pin, GPIO.OUT)
    GPIO.output(pin, GPIO.LOW)

# Actuator init
SERVO = None
if CONFIG["LOCK_DRIVER"].upper() == "SERVO":
    SERVO = Servo(CONFIG["SERVO_PIN"], CONFIG["SERVO_FREQ"])
    # Ensure locked at start
    SERVO.write(CONFIG["CLOSED_ANGLE"])
else:
    GPIO.setup(CONFIG["RELAY_PIN"], GPIO.OUT)
    GPIO.output(CONFIG["RELAY_PIN"], GPIO.LOW)

# I2C: mux, 4× sensors, 2× OLEDs
i2c = busio.I2C(board.SCL, board.SDA)
tca = TCA9548A(i2c)
TCA_ADDR = 0x70
mux = I2CDevice(i2c, TCA_ADDR)


def tca_select(channel: int):
    if channel < 0 or channel > 7:
        raise ValueError("TCA channel out of range")
    with mux:
        mux.i2c.writeto(TCA_ADDR, bytes([1 << channel]))

# Sensors on channels 0..3
sensors: List[TCS34725] = []
for ch in range(4):
    tca_select(ch)
    s = TCS34725(i2c)
    s.integration_time = 50
    s.gain = 16
    sensors.append(s)
    time.sleep(0.05)

# OLEDs on channels 4 (current) and 5 (history)
oled_displays = []
for ch in (4, 5):
    oled_i2c = tca[ch]
    oled = adafruit_ssd1306.SSD1306_I2C(128, 64, oled_i2c)
    oled.fill(0)
    oled.show()
    oled_displays.append(oled)

oled_current, oled_history = oled_displays
font = ImageFont.load_default()

# ========================
# ===== Game Logic =======
# ========================
COLORS = CONFIG["COLORS"]


def show(oled, text: str):
    image = Image.new("1", (oled.width, oled.height))
    draw = ImageDraw.Draw(image)
    draw.text((0, 0), text, font=font, fill=255)
    oled.image(image)
    oled.show()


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
    if c > CONFIG["MAX_CLEAR_NONWHITE"]:
        return "YELLOW"  # very bright -> likely yellow (high R+G)
    if rn > 0.4 and rn > gn * 1.2 and rn > bn * 1.2 and c < CONFIG["MAX_CLEAR_NONWHITE"]:
        return "RED"
    if gn > 0.4 and gn > rn * 1.2 and gn > bn * 1.2:
        return "GREEN"
    if bn > 0.4 and bn > rn * 1.2 and bn > gn * 1.2:
        return "BLUE"
    if rn > 0.35 and gn > 0.35 and bn < 0.25:
        return "YELLOW"
    return "UNKNOWN"


def read_row_colors(last: List[str]) -> List[str]:
    new_colors: List[str] = []
    for i, sensor in enumerate(sensors):
        tca_select(i)
        r, g, b, c = sensor.color_raw
        cname = get_color_name(r, g, b, c)
        if cname not in ("UNKNOWN", "BLACK"):
            new_colors.append(cname)
        else:
            # Keep previous if current read is unstable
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
DOOR_OPEN = False
history_notice = ""


def refresh_history():
    header = "Mastermind"
    if history_notice:
        header += f"\nNote: {history_notice}"
    lines = []
    for i, (g, rp, rc) in enumerate(history[-CONFIG["HISTORY_LINES"]:], start=max(1, len(history) - CONFIG["HISTORY_LINES"] + 1)):
        lines.append(f"{i:02d}: {' '.join(x[0] for x in g)}  (P{rp}+C{rc})")
    show(oled_history, header + "\n" + "\n".join(lines))


def set_all_feedback_off():
    for pin in CONFIG["LED_RIGHT_POS"] + CONFIG["LED_RIGHT_COLOR"]:
        GPIO.output(pin, GPIO.LOW)


# ========================
# ===== Lock Control =====
# ========================

def open_lock():
    global DOOR_OPEN
    if CONFIG["LOCK_DRIVER"].upper() == "SERVO":
        SERVO.write(CONFIG["OPEN_ANGLE"])
    else:
        GPIO.output(CONFIG["RELAY_PIN"], GPIO.HIGH)
    DOOR_OPEN = True


def close_lock():
    global DOOR_OPEN
    if CONFIG["LOCK_DRIVER"].upper() == "SERVO":
        SERVO.write(CONFIG["CLOSED_ANGLE"])
    else:
        GPIO.output(CONFIG["RELAY_PIN"], GPIO.LOW)
    DOOR_OPEN = False


def unlock_then_relock():
    # Temporary open for maintenance
    show(oled_current, "UNLOCKED!\nOpening…")
    if CONFIG["LOCK_DRIVER"].upper() == "SERVO":
        SERVO.write(CONFIG["OPEN_ANGLE"])
        time.sleep(CONFIG["UNLOCK_SECONDS"])
        SERVO.write(CONFIG["CLOSED_ANGLE"])
    else:
        GPIO.output(CONFIG["RELAY_PIN"], GPIO.HIGH)
        time.sleep(CONFIG["UNLOCK_SECONDS"])
        GPIO.output(CONFIG["RELAY_PIN"], GPIO.LOW)


# ========================
# ======= Main App =======
# ========================

def diagnostics():
    """Interactive hardware check for buttons, OLEDs, and LEDs.
    Hold BOTH buttons at boot for ~2s to enter this mode.
    Hold RESET for ~2s to exit.
    """
    show(oled_current, "Diagnostics\nHold RESET 5s to exit\nSELECT lights green LEDs\nRESET lights yellow LEDs")

    # LED chase
    for _ in range(2):
        for pin in CONFIG["LED_RIGHT_POS"] + CONFIG["LED_RIGHT_COLOR"]:
            GPIO.output(pin, GPIO.HIGH); time.sleep(0.05); GPIO.output(pin, GPIO.LOW)

    # Button/OLED live view
    while True:
        sel = BTN_SELECT.raw()
        rst = BTN_RESET.raw()
        show(oled_history, f"BTN live\nSELECT: {'DOWN' if sel else 'UP'}\nRESET: {'DOWN' if rst else 'UP'}\nDebounce: {CONFIG['DEBOUNCE_MS']}ms")
        # Mirror to feedback LEDs: SELECT lights green bar, RESET lights yellow bar
        for i, pin in enumerate(CONFIG["LED_RIGHT_POS"]):
            GPIO.output(pin, GPIO.HIGH if sel and i < 4 else GPIO.LOW)
        for i, pin in enumerate(CONFIG["LED_RIGHT_COLOR"]):
            GPIO.output(pin, GPIO.HIGH if rst and i < 4 else GPIO.LOW)
        if BTN_RESET.is_held(5.0):
            set_all_feedback_off()
            show(oled_current, "Exit diagnostics")
            time.sleep(0.4)
            return
        time.sleep(0.05)


def game_loop():
    global history
    attempt = 1
    history = []
    set_all_feedback_off()

    code = make_code()
    print("Secret code:", code)

    show(oled_current, "Place 4 colors\nPress SELECT to check\nRESET = delete\nBOTH = new game")
    refresh_history()

    last_colors = ["BLACK"] * CONFIG["CODE_LENGTH"]
    lockout_until = 0.0

    while True:
        # Handle resets / overrides
        if BTN_RESET.pressed():
            show(oled_current, "Resetting…")
            return  # start new game
        # Maintenance override: hold SELECT 5s (only when door is closed)
        if not DOOR_OPEN and BTN_SELECT.is_held(5.0):
            show(oled_current, "MAINTENANCE\nUnlocking…")
            unlock_then_relock()
            time.sleep(1.0)

        # Lockout handling
        if now() < lockout_until:
            remaining = int(lockout_until - now())
            show(oled_current, f"LOCKED OUT\nWait {remaining}s")
            time.sleep(0.2)
            continue

        # Read current colors
        colors_now = read_row_colors(last_colors)
        if colors_now != last_colors:
            last_colors = colors_now
        show(oled_current, f"Attempt {attempt}/{CONFIG['MAX_ATTEMPTS']}\n" + " ".join(last_colors))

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

            if rp == CONFIG["CODE_LENGTH"]:
                # Win: open and keep door open until user closes it (both 5s), then start new game
                set_all_feedback_off()
                for _ in range(3):
                    for pin in CONFIG["LED_RIGHT_POS"]:
                        GPIO.output(pin, GPIO.HIGH); time.sleep(0.05); GPIO.output(pin, GPIO.LOW)
                    for pin in CONFIG["LED_RIGHT_COLOR"]:
                        GPIO.output(pin, GPIO.HIGH); time.sleep(0.05); GPIO.output(pin, GPIO.LOW)
                set_all_feedback_off()
                show(oled_history, "You won! 🎉")
                open_lock()
                show(oled_current, "Door OPEN\nHold BOTH 5s to close\nThen new game")
                # Wait until BOTH are held 5s to close
                hold_start = None
                while True:
                    if BTN_SELECT.raw() and BTN_RESET.raw():
                        if hold_start is None:
                            hold_start = now()
                        elif now() - hold_start >= 5.0:
                            close_lock()
                            time.sleep(0.5)
                            return  # start fresh game
                    else:
                        hold_start = None
                    time.sleep(0.05)

            attempt += 1
            if attempt > CONFIG["MAX_ATTEMPTS"]:
                show(oled_history, "Out of attempts!")
                # brief lockout
                lockout_until = now() + CONFIG["LOCKOUT_SECONDS"]
                # flash LEDs to indicate lockout
                for _ in range(5):
                    for pin in CONFIG["LED_RIGHT_POS"] + CONFIG["LED_RIGHT_COLOR"]:
                        GPIO.output(pin, GPIO.HIGH)
                    time.sleep(0.1)
                    set_all_feedback_off()
                    time.sleep(0.1)
                # reset attempts after lockout
                attempt = 1
                history = []
                refresh_history()

        time.sleep(0.08)


def main():
    try:
        # Enter diagnostics if both buttons are held for ~2s at startup
        t0 = now()
        while now() - t0 < 2.0:
            if BTN_SELECT.raw() and BTN_RESET.raw():
                diagnostics()
                break
            time.sleep(0.05)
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
