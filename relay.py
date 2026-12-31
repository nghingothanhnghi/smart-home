"""
relay.py
--------
Low-level hardware abstraction for every actuator channel. Channels
are built straight from config.TYPE_TO_GPIO / config.TYPE_TO_HARDWARE
instead of a hand-maintained light/door list, so adding a new
actuator type is a config.py-only change.

Two hardware kinds (config.TYPE_TO_HARDWARE):
  - "relay"  : simple digital active-low channel (pump, fan, light,
               valve) - on/off only.
  - "mosfet" : PWM-capable channel (water_pump) - supports a 0-100%
               speed via config.PUMP_SPEED, in addition to plain
               on/off (speed 0 == off, any speed > 0 == on).

Every channel starts OFF at boot (RelayChannel.__init__), and
config.ACTUATOR_STATES / config.PUMP_SPEED are kept in sync with the
actual GPIO output on every change, so anything reading those dicts
(oled_display.py, control.py's state push) never lies about what's
physically energized.

Reported-state acknowledgements: every time a channel's hardware state
actually changes (or the pin write FAILS), the result is queued in
config.PENDING_STATE_REPORTS[actuator_type] =
{"reported_state": bool, "error": str|None}. control.py's
report_pending_states() delivers them to
POST /hydro/actuator/{actuator_id}/reported-state. The dict is keyed
by actuator type, so rapid changes while offline coalesce - only the
LATEST applied state per channel is reported after reconnect.
Re-commanding the same state is a no-op and queues nothing.

Safety watchdog: config.py doesn't define a max-on-time ceiling for
this deployment, so a sane default is used unless one is added
(config.DEFAULT_MAX_ON_TIME_S) - protects against a stuck command or
dropped connection leaving a pump/valve/light energized indefinitely.

Pin sourcing: every pin used here - config.TYPE_TO_GPIO's values,
config.DOOR_OPEN_PIN, config.DOOR_CLOSE_PIN - is a *descriptor* handed
to gpio_manager.py, not a raw GPIO number. This file never imports
machine.Pin/PWM directly, so it doesn't need to know or care whether a
given channel is a native ESP32 GPIO or a pin on an I2C GPIO expander
(see gpio_manager.py and mcp23017.py) - that's resolved once, at
channel-construction time, and everything below just calls
.value()/.on()/.off()/.duty() on whatever object came back.
"""

import time

import config
import gpio_manager

# config.py may not define this yet - create it so relay.py never
# crashes the boot on an AttributeError.
if not hasattr(config, "PENDING_STATE_REPORTS"):
    config.PENDING_STATE_REPORTS = {}

PWM_FREQ_HZ = 1000
DEFAULT_MAX_ON_TIME_S = getattr(config, "DEFAULT_MAX_ON_TIME_S", 12 * 60 * 60)  # 12h


def _queue_report(actuator_type, state, error=None):
    """Latest-wins, one slot per actuator type (coalesces while offline)."""
    config.PENDING_STATE_REPORTS[actuator_type] = {
        "reported_state": bool(state),
        "error": error,
    }


class RelayChannel:
    """A single actuator output, driven either as a plain relay or PWM."""

    def __init__(self, actuator_type, pin_no, hardware="relay",
                 max_on_time_s=None):
        self.actuator_type = actuator_type
        self.pin_key = str(pin_no)
        self.hardware = hardware
        self.active_low = config.RELAY_ACTIVE_LOW if hasattr(config, "RELAY_ACTIVE_LOW") else True
        self.max_on_time_s = DEFAULT_MAX_ON_TIME_S if max_on_time_s is None else max_on_time_s

        if hardware == "mosfet":
            # Raises a clear error here (not a mysterious later
            # failure) if pin_no turns out to be a GPIO-expander
            # descriptor - see gpio_manager.get_pwm_pin's docstring.
            self._pin = gpio_manager.get_pwm_pin(pin_no, PWM_FREQ_HZ)
        else:
            self._pin = gpio_manager.get_digital_pin(pin_no, mode="out")

        self._on = None  # unknown until the first set() below - forces that first write through
        self._speed = 0
        self._on_since = None
        self.set(False)  # start safe: everything OFF at boot

    # ---- low level ----
    def _write_digital(self, energize):
        if self.hardware == "mosfet":
            self._pin.duty(0 if not energize else 1023)
        else:
            level = 0 if (self.active_low and energize) else (
                1 if self.active_low else int(energize)
            )
            self._pin.value(level)

    def _write_pwm_speed(self, speed_pct):
        duty = int((speed_pct / 100) * 1023)
        if self.active_low:
            duty = 1023 - duty
        self._pin.duty(duty)

    def _fail(self, what, exc):
        """A pin write raised: queue an error report (state treated as OFF), then re-raise."""
        _queue_report(self.actuator_type, False, "%s write failed: %s" % (what, exc))

    # ---- public API ----
    def set(self, energize):
        """
        Re-commanding the same state is a no-op: it skips the GPIO/PWM
        write and, critically, doesn't reset _on_since. Without this,
        a backend that re-sends the same command every poll cycle (as
        this one does) would keep resetting the safety-sweep timer on
        every tick and the max-on-time watchdog would never trip.
        """
        if energize == self._on:
            return
        try:
            self._write_digital(energize)
        except Exception as e:
            self._fail("PWM" if self.hardware == "mosfet" else "GPIO", e)
            raise
        self._on = energize
        self._speed = 100 if energize else 0
        self._on_since = time.time() if energize else None
        self._sync_state()

    def set_speed(self, speed_pct):
        """Only meaningful for hardware == 'mosfet'; falls back to on/off."""
        speed_pct = max(0, min(100, speed_pct))
        if speed_pct == self._speed:
            return  # same reason as set() above - avoid resetting _on_since for no reason
        try:
            if self.hardware == "mosfet":
                self._write_pwm_speed(speed_pct)
            else:
                self._write_digital(speed_pct > 0)
        except Exception as e:
            self._fail("PWM" if self.hardware == "mosfet" else "GPIO", e)
            raise
        self._speed = speed_pct
        self._on = speed_pct > 0
        self._on_since = time.time() if self._on else None
        self._sync_state()

    def on(self):
        self.set(True)

    def off(self):
        self.set(False)

    def toggle(self):
        self.set(not self._on)

    def is_on(self):
        return self._on

    def speed(self):
        return self._speed

    def seconds_on(self):
        if not self._on or self._on_since is None:
            return 0
        return time.time() - self._on_since

    def exceeded_max_on_time(self):
        return self._on and self.seconds_on() > self.max_on_time_s

    def _sync_state(self):
        config.ACTUATOR_STATES[self.pin_key] = 1 if self._on else 0
        if self.pin_key in config.PUMP_SPEED:
            config.PUMP_SPEED[self.pin_key] = self._speed
        # Hardware really changed -> queue the acknowledgement
        # (mosfet: reported_state is speed > 0, same as self._on).
        _queue_report(self.actuator_type, self._on)


class DoorChannel:
    """
    Interlocked OPEN/CLOSE pair for a sliding door, exposed through
    the same on()/off()/toggle()/is_on() interface as RelayChannel so
    actuators.py and control.py don't need to know the difference.
    on() = open, off() = close.

    Reported state = the logical commanded position (True = open).
    stop() and the end of a PULSE-mode pulse do NOT queue a report:
    they release the pins without asserting a position.
    """

    def __init__(self, open_pin, close_pin, mode="PULSE",
                 pulse_s=2, max_run_s=20):
        self.actuator_type = "sliding_door"
        self.hardware = "door"
        self.mode = mode
        self.pulse_s = pulse_s
        self.max_run_s = max_run_s
        self.active_low = config.RELAY_ACTIVE_LOW if hasattr(config, "RELAY_ACTIVE_LOW") else True

        self._open_pin = gpio_manager.get_digital_pin(open_pin, mode="out")
        self._close_pin = gpio_manager.get_digital_pin(close_pin, mode="out")
        self._write(self._open_pin, False)
        self._write(self._close_pin, False)

        self._on = False            # False = closed, True = open (last commanded)
        self._running_since = None  # HOLD mode only
        self._pulse_release_at = None # PULSE mode only: monotonic deadline to auto-release
        self.set(False)             # start safe: closed, both pins de-energized

    def _write(self, pin, energize):
        level = 0 if (self.active_low and energize) else (1 if self.active_low else int(energize))
        pin.value(level)

    def set(self, want_open):
        if (want_open == self._on and self._running_since is None
                and self._pulse_release_at is None):
            return  # no-op, same as RelayChannel.set()

        target, other = (self._open_pin, self._close_pin) if want_open else (self._close_pin, self._open_pin)
        try:
            self._write(other, False)   # interlock: always drop the opposite side first
            self._write(target, True)
        except Exception as e:
            # Best effort: never leave either side energized after a failed write.
            try:
                self._write(self._open_pin, False)
                self._write(self._close_pin, False)
            except Exception:
                pass
            self._running_since = None
            self._pulse_release_at = None
            _queue_report(self.actuator_type, False, "GPIO write failed: %s" % e)
            raise

        if self.mode == "PULSE":
            # NON-BLOCKING: previously this did time.sleep(self.pulse_s)
            # here, which stalled the entire main_loop (no command
            # polling, no heartbeat, no safety sweep, no OLED refresh)
            # for the full pulse duration on every door command.
            # Instead, record when the pulse should end; RelayManager's
            # per-tick service_pulses() (called from main_loop) does
            # the actual de-energize once that deadline passes.
            self._pulse_release_at = time.time() + self.pulse_s
            self._running_since = None
        else:  # HOLD
            self._running_since = time.time()
            self._pulse_release_at = None

        self._on = want_open
        config.ACTUATOR_STATES["door"] = 1 if self._on else 0
        _queue_report(self.actuator_type, self._on)

    def stop(self):
        """HOLD-mode safety release - drops both pins without asserting a position."""
        self._write(self._open_pin, False)
        self._write(self._close_pin, False)
        self._running_since = None
        self._pulse_release_at = None

    # ---- PULSE-mode servicing (called every main_loop tick) ----
    def pulse_due(self):
        """True once an in-flight PULSE-mode pulse has reached its release deadline."""
        return self._pulse_release_at is not None and time.time() >= self._pulse_release_at

    def release_pulse(self):
        """
        De-energize the currently-pulsing pin. Distinct from stop():
        this is the ordinary, expected end of a PULSE-mode command,
        not a safety trip, so callers shouldn't log it as one. Logical
        state (_on / ACTUATOR_STATES) is untouched - it was already
        set correctly in set().
        """
        if self._pulse_release_at is None:
            return
        self._write(self._open_pin, False)
        self._write(self._close_pin, False)
        self._pulse_release_at = None

    def on(self):
        self.set(True)

    def off(self):
        self.set(False)

    def toggle(self):
        self.set(not self._on)

    def is_on(self):
        return self._on

    def speed(self):
        return 100 if self._on else 0

    def seconds_on(self):
        if self.mode == "HOLD" and self._running_since is not None:
            return time.time() - self._running_since
        return 0

    def exceeded_max_on_time(self):
        return self.mode == "HOLD" and self._running_since is not None and self.seconds_on() > self.max_run_s

class RelayManager:
    """Owns all actuator channels, built from config.TYPE_TO_GPIO."""

    def __init__(self):
        self.channels = {}  # actuator_type -> RelayChannel

        for actuator_type, pin_no in config.TYPE_TO_GPIO.items():
            hardware = config.TYPE_TO_HARDWARE.get(actuator_type, "relay")

            if hardware == "door":
                self.channels[actuator_type] = DoorChannel(
                    open_pin=config.DOOR_OPEN_PIN,
                    close_pin=config.DOOR_CLOSE_PIN,
                    mode=getattr(config, "DOOR_MODE", "PULSE"),
                    pulse_s=getattr(config, "DOOR_PULSE_S", 2),
                    max_run_s=getattr(config, "DOOR_MAX_RUN_S", 20),
                )
            else:
                self.channels[actuator_type] = RelayChannel(
                    actuator_type=actuator_type, pin_no=pin_no, hardware=hardware
                )

    def get(self, actuator_type):
        return self.channels.get(actuator_type)

    def all_off(self):
        for ch in self.channels.values():
            if ch.hardware == "door" and getattr(config, "EMERGENCY_STOPPED", False):
                ch.stop()   # off() would drive it closed
            else:
                ch.off()

    # ---- safety sweep ----
    def safety_sweep(self):
        """
        Call periodically from the main loop. Force-off any channel
        that has exceeded its allowed on-time. Returns a list of
        actuator types that were force-stopped, for logging/telemetry.
        (A relay force-off queues a reported-state OFF, so the backend
        learns the hardware no longer matches what it commanded.)
        """
        tripped = []
        for actuator_type, ch in self.channels.items():
            if ch.exceeded_max_on_time():
                if hasattr(ch, "stop"):
                    ch.stop()   # door: release both pins, don't assert a closed position
                else:
                    ch.off()
                tripped.append(actuator_type)
        return tripped

    # ---- non-blocking pulse servicing (PULSE-mode doors) ----
    def service_pulses(self):
        """
        Call every main loop tick (cheap - just a deadline check).
        Releases any DoorChannel whose PULSE-mode pulse has timed out.
        This replaces the old time.sleep(pulse_s) that used to block
        the whole loop inside DoorChannel.set(). Not logged as a trip
        (unlike safety_sweep) since this is the pulse completing
        normally, not a stuck/runaway channel.
        """
        for ch in self.channels.values():
            if hasattr(ch, "pulse_due") and ch.pulse_due():
                ch.release_pulse()

    def state_snapshot(self):
        return {t: ch.is_on() for t, ch in self.channels.items()}

    def speed_snapshot(self):
        return {t: ch.speed() for t, ch in self.channels.items() if ch.hardware == "mosfet"}