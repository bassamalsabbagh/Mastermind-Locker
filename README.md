# Mastermind Locker

A locker you open by cracking a colour code. It plays Mastermind with real coloured pieces: a Raspberry Pi reads the four pieces you place, scores each guess with LEDs, and opens the lock when the code is right.

<p align="center"><img src="assets/locker-front.png" width="320" alt="The finished locker's front panel: an OLED screen, the Select and Reset buttons, and the green and yellow score LEDs."><br><sub>The finished locker (Nov 2025).</sub></p>

I wrote this game program for the locker my team of four built in Mechatronics 1 at Reykjavik University (Nov 2025). The first two commits come from our course repository and keep their original dates (27 October 2025).

This is that 27 October version. The finished locker changed a few things after it: 10 attempts instead of 12, one screen that shows only the last guess, and a geared DC motor on the latch in place of the servo.

## How it plays

- Place four pieces (red, blue, green or yellow) and press **SELECT** to check the guess.
- Green LEDs count the right colours in the right place; yellow LEDs count the right colours in the wrong place.
- One screen shows the current guess, the other the last six guesses with their scores.
- Twelve attempts, then a 30 s lockout. Crack the code and the lock opens; hold both buttons for 5 s to close it and start a new game.
- **RESET** starts a new code. Holding **SELECT** for 5 s opens the lock briefly for maintenance, and holding both buttons at power-up runs a hardware check.

## Hardware

| Part | Connection |
|---|---|
| Raspberry Pi | runs the program (RPi.GPIO, BCM pin numbers) |
| 4 × TCS34725 colour sensor | I²C through a TCA9548A multiplexer, channels 0–3 |
| 2 × SSD1306 128×64 OLED | multiplexer channel 4 (current guess) and 5 (history) |
| SELECT / RESET buttons | GPIO 24 / 23, to ground |
| 4 green LEDs (right place) | GPIO 26, 16, 20, 21 |
| 4 yellow LEDs (right colour) | GPIO 10, 9, 27, 17 |
| Lock | a servo on GPIO 18, or a relay or motor driver on GPIO 12 |

Pins, colours, attempts and the colour thresholds are all in `CONFIG` at the top of `mastermind_locker.py`.

## Run it

1. Turn on I²C on the Pi: `sudo raspi-config` → Interface Options → I2C.
2. Install the libraries:

   ```
   pip install RPi.GPIO adafruit-blinka adafruit-circuitpython-tcs34725 adafruit-circuitpython-ssd1306 adafruit-circuitpython-tca9548a pillow
   ```

3. Start it: `python3 mastermind_locker.py`
