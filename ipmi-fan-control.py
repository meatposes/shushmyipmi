#!/usr/bin/env python3
"""
ipmi-fan-control.py
Supermicro X10 IPMI dynamic fan control daemon.

Thermal curve:
  < RAMP_START_TEMP : fans at MIN_SPEED
  RAMP_START_TEMP to RAMP_END_TEMP : linear interpolation MIN_SPEED -> MAX_SPEED
  >= PANIC_TEMP : step up aggressively every interval

See README.md for installation and configuration.
"""

import subprocess
import time
import glob
import logging

logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s %(levelname)s %(message)s',
    handlers=[logging.StreamHandler()]
)
log = logging.getLogger("ipmi-fan-control")

# ── Configuration ─────────────────────────────────────────────────────────────

MAX_SPEED       = 0x64   # Maximum fan speed (ceiling), shared across all zones

# Fan zones: list of (zone_index, min_speed) tuples.
# X10 1U boards typically have 2 zones (CPU=0x00, peripheral=0x01).
# X11 4U/GPU chassis (e.g. X11DPG-OT / SYS-4029GP-TRT) can expose more —
# probe with `ipmitool raw 0x30 0x70 0x66 0x00 <zone>` for each index before
# assuming only 2 exist. Each zone can have its own idle floor.
FAN_ZONES = [
    (0x00, 0x10),   # CPU / system
    (0x01, 0x10),   # CPU / system
    (0x02, 0x06),   # GPU-designated, idle-only until GPUs installed
    (0x03, 0x06),   # GPU-designated, idle-only until GPUs installed
]
RAMP_START_TEMP = 50     # °C — below this, fans run at MIN_SPEED
RAMP_END_TEMP   = 70     # °C — above this, panic mode kicks in
PANIC_TEMP      = 70     # °C — step up aggressively above this
STEP_UP         = 0x10   # How much to increase speed per interval in panic mode
MAX_STEP_UP     = 0x08   # Max increase per interval in ramp zone
DEADBAND        = 0x04   # Minimum change required to issue a new fan speed command
CHECK_INTERVAL  = 10     # Seconds between checks

# ── IPMI helpers ──────────────────────────────────────────────────────────────

# Lowest floor across all zones — the logical "idle" reference point that
# current_speed is tracked against. Each zone clamps up to its own floor
# when actually written (see set_fans), so a zone with a higher floor than
# this just never gets commanded below it.
MIN_SPEED = min(floor for _, floor in FAN_ZONES)

current_speed = MIN_SPEED

def ipmitool(*args):
    cmd = ["ipmitool"] + list(args)
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        log.error(f"ipmitool failed: {result.stderr.strip()}")
        raise RuntimeError(f"ipmitool error: {result.stderr.strip()}")
    time.sleep(0.5)
    return result.stdout.strip()

def set_fans(speed):
    speed = max(MIN_SPEED, min(MAX_SPEED, speed))
    applied = {}
    for zone, floor in FAN_ZONES:
        zone_speed = max(floor, speed)
        ipmitool("raw", "0x30", "0x70", "0x66", "0x01", hex(zone), hex(zone_speed))
        applied[zone] = zone_speed
    log.info(f"Fan speed target {hex(speed)} -> " + ", ".join(f"zone{hex(z)}={hex(s)}" for z, s in applied.items()))
    return speed

def get_fan_speed_from_ipmi():
    try:
        zone, floor = FAN_ZONES[0]
        out = ipmitool("raw", "0x30", "0x70", "0x66", "0x00", hex(zone))
        return int(out.strip(), 16)
    except Exception as e:
        log.error(f"Could not read fan speed from BMC: {e}")
        return None

def get_cpu_temps():
    temps = []
    for path in glob.glob("/sys/class/hwmon/hwmon*/"):
        try:
            name = open(path + "name").read().strip()
            if name != "coretemp":
                continue
            for tf in glob.glob(path + "temp*_input"):
                label_file = tf.replace("_input", "_label")
                try:
                    label = open(label_file).read().strip()
                except Exception:
                    continue
                if not label.startswith("Core"):
                    continue
                temps.append(int(open(tf).read().strip()) / 1000)
        except Exception as e:
            log.error(f"Error reading temps from {path}: {e}")
    return temps

def calc_target_speed(temp):
    if temp < RAMP_START_TEMP:
        return MIN_SPEED
    elif temp >= PANIC_TEMP:
        return None  # handled separately
    else:
        ratio = (temp - RAMP_START_TEMP) / (RAMP_END_TEMP - RAMP_START_TEMP)
        return int(MIN_SPEED + ratio * (MAX_SPEED - MIN_SPEED))

# ── Main loop ─────────────────────────────────────────────────────────────────

def main():
    global current_speed
    log.info("Starting IPMI fan control daemon")

    # Set fan mode ONCE at startup — Full mode (0x01) is the only mode that
    # reliably accepts zone speed overrides. Do NOT call this in the loop;
    # it causes a momentary 100% fan spike every time it is issued.
    log.info("Setting Full mode (0x01) once at startup")
    ipmitool("raw", "0x30", "0x45", "0x01", "0x01")
    time.sleep(1)

    try:
        current_speed = set_fans(MIN_SPEED)
    except Exception as e:
        log.error(f"Failed to set initial fan speed: {e}")
        raise

    while True:
        try:
            # Detect and correct BMC overrides without re-issuing mode command
            actual = get_fan_speed_from_ipmi()
            expected = max(FAN_ZONES[0][1], current_speed)
            if actual is not None and actual != expected:
                log.warning(f"BMC override detected! Got {hex(actual)}, correcting to {hex(current_speed)}")
                set_fans(current_speed)

            temps = get_cpu_temps()
            if not temps:
                log.warning("No CPU temps found, skipping")
                time.sleep(CHECK_INTERVAL)
                continue

            max_temp = max(temps)

            if max_temp >= PANIC_TEMP:
                new_speed = current_speed + STEP_UP
                log.info(f"PANIC: {max_temp:.1f}°C >= {PANIC_TEMP}°C, stepping {hex(current_speed)} -> {hex(new_speed)}")
                current_speed = set_fans(new_speed)

            else:
                target = calc_target_speed(max_temp)
                log.info(f"Max core temp: {max_temp:.1f}°C, target: {hex(target)}, current: {hex(current_speed)}")

                if target > current_speed:
                    new_speed = min(target, current_speed + MAX_STEP_UP)
                    if new_speed - current_speed >= DEADBAND:
                        log.info(f"Ramping up {hex(current_speed)} -> {hex(new_speed)}")
                        current_speed = set_fans(new_speed)
                elif target < current_speed:
                    if current_speed - target >= DEADBAND:
                        log.info(f"Ramping down {hex(current_speed)} -> {hex(target)}")
                        current_speed = set_fans(target)

        except Exception as e:
            log.error(f"Loop error: {e}")

        time.sleep(CHECK_INTERVAL)

if __name__ == "__main__":
    main()
