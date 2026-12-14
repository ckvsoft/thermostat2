#  -*- coding: utf-8 -*-
#
# Copyright (c) 2023-2026 Chris (ckvsoft) <chris@ckvsoft.at>
# SPDX-License-Identifier: MIT
#
#  HotWaterControl - controls a Shelly smart plug that feeds a water
#  heater (Warmwasser-Heizstab) based on SEUSS spot-market price data
#  and the domestic water temperature.
#
#  thermostat2 polls SEUSS /api/prices over HTTP and, together with the
#  current water temperature (received on MQTT topic Heizung/Cmd by the
#  main thermostat module), decides whether the heater plug should be
#  on or off.
#
#  Control logic (temperature hysteresis):
#
#      water >  target_temp            -> OFF  (warm enough)
#      water <  min_temp               -> ON   (emergency) -- but ONLY
#                                         inside the force window
#                                         (force_start_hour..force_end_hour,
#                                         default 9:00-18:00: the day zone,
#                                         where hot water is typically used).
#                                         Outside it (night) the water below
#                                         min_temp does NOT force heating.
#      min_temp <= water and cheap AND water < target - hysteresis -> ON
#      otherwise                       -> OFF
#
#      "cheap" is either the SEUSS charging block flag (default) or --
#      with cheap_hours > 0 in the config -- the N cheapest hours of
#      today computed locally from the hourly price curve (like
#      number_of_lowest_prices for the SEUSS switches, but with an own
#      count for the slow heating rod that needs many hours).
#
#  Fail-safe: when SEUSS is unreachable the cheap-price flag falls back
#  to "not cheap", so the heater only switches on when the water is
#  actually cold (and inside the force window) -> hot water stays
#  guaranteed during the day.

import json
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor


class HotWaterControl:
    def __init__(self, settings=None):
        settings = settings or {}
        self.enabled = int(settings.get("enabled", 0))
        self.seuss_url = str(settings.get("seuss_url", "http://localhost:5000")).rstrip("/")
        self.poll_interval = int(settings.get("poll_interval_seconds", 300))
        self.target_temp = float(settings.get("target_temp", 55.0))
        self.min_temp = float(settings.get("min_temp", 42.0))
        self.hysteresis = float(settings.get("hysteresis", 1.5))
        self.shelly_ip = str(settings.get("shelly_ip", ""))
        self.shelly_relay = int(settings.get("shelly_relay", 0))
        self.min_on_seconds = float(settings.get("min_on_seconds", 600))
        self.min_off_seconds = float(settings.get("min_off_seconds", 60))
        self.http_timeout = float(settings.get("http_timeout", 8))
        # Emergency window during which "water below min_temp" forces
        # heating regardless of price (default 9:00-18:00, the day zone
        # where hot water is typically used). Outside (night) the
        # cheap-block rule alone decides.
        self.force_start_hour = int(settings.get("force_start_hour", 9))
        self.force_end_hour = int(settings.get("force_end_hour", 18))
        # Number of cheapest hours of today the heater may use ("like the
        # SEUSS switches": number_of_lowest_prices). Example: 10 = the
        # heater runs inside the 10 cheapest hours of today while the
        # water is below target. 0 = use the SEUSS charging blocks
        # (in_cheap_block flag, blocks chosen by the SEUSS config).
        self.cheap_hours = int(settings.get("cheap_hours", 0))

        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None

        # Latest price snapshot from SEUSS
        self.current_price = None
        self.in_cheap_block = False
        self.avg_today = None
        self.avg_tomorrow = None
        self.prices_today = {}
        self.prices_tomorrow = {}
        self.colors_today = {}
        self.colors_tomorrow = {}
        self.hard_cap = None
        self.market = None
        self.timestamp = None
        self.seuss_reachable = False
        self.last_error = None
        # Battery snapshot from SEUSS /api/battery (display only -- the
        # "Akkuladezeile" on the sleep screen). Never touches control.
        self.battery_soc_percent = None
        self.battery_state = None
        self.battery_capacity_wh = None
        # Cheap-hours selection (local date guarded): _cheap_set holds the
        # hour indices of the cheap_hours cheapest hours of today,
        # _prices_date is the local date of the last successful poll.
        self._cheap_set = set()
        self._prices_date = None

        # Heater relay state
        self.heater_state = "off"
        self.last_state_change = 0.0
        self.last_decision = None
        # Manual override ("touch on the sleep screen"): heater forced ON
        # until this unix timestamp (default: today 23:00). 0 = no override.
        self.override_until = 0.0

        # Optional callback receiving get_status() dict (UI update)
        self.ui_callback = None

        # Single worker for the (up to http_timeout second) Shelly relay
        # calls: one reusable thread instead of a fresh one per switch, so
        # a slow/unreachable plug can not pile up threads.
        self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="shelly")
        # Generation of the most recent switch attempt: a failed attempt
        # only rolls back if no newer decision has superseded it.
        self._switch_generation = 0
        # After a failed switch, suppress further attempts until this
        # time (re-evaluated on the next temperature update) so an
        # unreachable plug cannot pile up queued calls.
        self._next_switch_retry_after = 0.0
        # True while the current heating run was started by the force
        # rule (below min_temp in the force window). Such a run goes
        # through to the target even when the cheap window ends; a
        # cheap-started run stops when its cheap window ends (by design).
        self._run_was_force = False
        # False from process start until the target is reached once:
        # after a restart the heating run is resumed (when cheap)
        # until the target, instead of waiting for a fresh drop below
        # target-hysteresis. The hysteresis restart gate only applies
        # after the target was reached in this process (owner, 14.12.).
        self._target_reached_since_start = False

    # ------------------------------------------------------------------ lifecycle

    def start(self):
        if not self.enabled or self._thread is not None:
            return
        self._stop.clear()
        if self._executor is None:
            self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="shelly")
        self._thread = threading.Thread(
            target=self._poll_loop, daemon=True, name="hotwater-poll"
        )
        self._thread.start()

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=5)
            self._thread = None
        # let an in-flight Shelly switch finish, then release the worker
        if self._executor is not None:
            self._executor.shutdown(wait=True)
            self._executor = None

    # ------------------------------------------------------------------ polling

    def _sync_relay_state(self):
        """Startup sync: adopt the relay's ACTUAL state.

        Without this, a fresh process believes heater_state == "off" while
        the plug may still be physically ON (e.g. the old process switched
        it on right before the restart). The controller then never sends
        an OFF command ("decision == heater_state -> return") and the
        heater stays on indefinitely -> boiler overheats.
        Seen 2026-12-13: plug ran ~5 h past the target temp."""
        if not self.shelly_ip:
            return
        url = f"http://{self.shelly_ip}/relay/{self.shelly_relay}"
        try:
            with urllib.request.urlopen(url, timeout=self.http_timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            is_on = bool(data.get("ison"))
            with self._lock:
                self.heater_state = "on" if is_on else "off"
                # Adopting OFF: the actual last switch time is unknown,
                # so do not let min_off block the first (resume) start
                # for a full min_off after every restart. Adopting ON
                # keeps now as a conservative min_on start.
                self.last_state_change = time.time() if is_on else 0.0
        except Exception as e:
            # Plug unreachable: assume "off" so a stale "on" belief can
            # never block a future OFF decision. No command sent.
            with self._lock:
                self.heater_state = "off"
            self._set_error(f"relay sync failed: {e}")

    def _poll_loop(self):
        # Adopt the relay's real state BEFORE any decision can fire.
        self._sync_relay_state()
        while not self._stop.is_set():
            try:
                self.poll()
            except Exception as e:
                self._set_offline(f"poll error: {e}")
            self._stop.wait(self.poll_interval)

    def poll(self):
        """Fetch the price snapshot from SEUSS /api/prices."""
        url = f"{self.seuss_url}/api/prices"
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.http_timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            self._set_offline(f"{type(e).__name__}: {e}")
            return

        with self._lock:
            self.current_price = data.get("current_price")
            self.in_cheap_block = bool(data.get("in_cheap_block", False))
            self.avg_today = data.get("avg_today")
            self.avg_tomorrow = data.get("avg_tomorrow")
            self.prices_today = data.get("prices_today", {}) or {}
            self.prices_tomorrow = data.get("prices_tomorrow", {}) or {}
            self.colors_today = data.get("colors_today", {}) or {}
            self.colors_tomorrow = data.get("colors_tomorrow", {}) or {}
            self.hard_cap = data.get("hard_cap")
            self.market = data.get("market")
            self.timestamp = data.get("timestamp")
            self.seuss_reachable = True
            self.last_error = None
            self._prices_date = time.strftime("%Y-%m-%d")
            self._recompute_cheap_set()

        self._poll_battery()
        self._notify_ui()

    def _poll_battery(self):
        """Fetch the battery snapshot from SEUSS /api/battery for the
        Akkuladezeile (SOC + charging/discharging/idle). Display only:
        a failure here never affects the heater control, it just leaves
        the last known battery values on screen."""
        url = f"{self.seuss_url}/api/battery"
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.http_timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as e:
            with self._lock:
                self.last_error = f"battery poll: {e}"
            return
        with self._lock:
            self.battery_soc_percent = data.get("soc_percent")
            self.battery_state = data.get("state")
            self.battery_capacity_wh = data.get("capacity_wh")

    def _set_offline(self, reason):
        with self._lock:
            self.seuss_reachable = False
            self.last_error = reason
            # Conservative fallback: without fresh price data we must NOT
            # claim cheap power -- the heater then only runs when the
            # water is actually cold (below min_temp).
            self.in_cheap_block = False
        self._notify_ui()

    # ------------------------------------------------------------------ override

    def force_on(self, until_ts=None):
        """Manual override: heater ON now until <until_ts> and as long as
        the water is below min_temp. Default deadline: today 23:00."""
        if not self.enabled:
            return
        if until_ts is None:
            lt = time.localtime()
            until_ts = time.mktime((lt.tm_year, lt.tm_mon, lt.tm_mday,
                                    23, 0, 0, 0, 0, -1))
            if until_ts <= time.time():
                # past 23:00 -> override until tomorrow 23:00
                until_ts += 24 * 3600
        with self._lock:
            self.override_until = float(until_ts)
        self._apply("on", "manual override", force=True)
        self._notify_ui()

    def force_off(self):
        """Cancel the manual override and switch the heater off."""
        if not self.enabled:
            return
        with self._lock:
            self.override_until = 0
        self._apply("off", "manual override cancelled", force=True)
        self._notify_ui()

    # ------------------------------------------------------------------ heater

    def _recompute_cheap_set(self):
        """Pick the cheap_hours cheapest hours of today out of the
        hourly price curve. Caller must hold self._lock."""
        if self.cheap_hours <= 0:
            self._cheap_set = set()
            return
        hours = []
        for key, price in (self.prices_today or {}).items():
            try:
                hours.append((float(price), int(key)))
            except (TypeError, ValueError):
                continue
        hours.sort()
        self._cheap_set = {h for _, h in hours[:self.cheap_hours]}

    def _is_cheap_now(self):
        """Effective 'cheap power' flag for the heater decision.
        Caller must hold self._lock. With cheap_hours > 0 the locally
        selected cheapest hours decide, otherwise the SEUSS
        in_cheap_block flag. Stale/offline data is never 'cheap'.

        Exception (owner, 14.12.2026): cheap_hours >= 24 is round-the-
        clock heating by design - SEUSS data is irrelevant then, so
        always cheap regardless of reachability, date or price set.
        An SEUSS outage must not stop hot water in 24h mode."""
        if self.cheap_hours <= 0:
            return self.in_cheap_block
        if self.cheap_hours >= 24:
            return True
        if not self.seuss_reachable:
            return False
        if self._prices_date != time.strftime("%Y-%m-%d"):
            return False
        return int(time.strftime("%H")) in self._cheap_set

    def update_water_temp(self, water_temp):
        """
        Feed the current domestic water temperature into the control
        logic. water_temp may be numeric or "n/a" (stale MQTT feed);
        non-numeric values leave the relay state untouched so we never
        flip the heater on uncertain readings. Returns the relay state.
        """
        if not self.enabled:
            return self.heater_state

        try:
            temp = float(water_temp)
        except (TypeError, ValueError):
            return self.heater_state

        with self._lock:
            cheap = self._is_cheap_now()
            override_until = self.override_until

        now = time.time()
        if override_until and now < override_until:
            if temp >= self.target_temp or temp > self.min_temp:
                # Override fulfilled: above min temp (or target) ->
                # end the override and resume the normal logic.
                with self._lock:
                    self.override_until = 0
                decision, reason = self._decide(temp, cheap)
                return self._apply(decision, reason)
            decision, reason = self._override_decision(temp)
            return self._apply(decision, reason)
        decision, reason = self._decide(temp, cheap)
        return self._apply(decision, reason)

    def _override_decision(self, temp):
        """Manual override is active and water is below min temp: heat."""
        return "on", "manual override active"

    def _decide(self, temp, cheap):
        """Decision -> ('on' | 'off', reason string).

        Hysteresis is a state machine (owner, 14.12.2026), not a pure
        threshold: once a heating run has started (cheap block below
        target-hysteresis, or below min_temp inside the force window)
        it runs through until the target is reached. The hysteresis
        lower bound only gates the *restart* after the target was
        reached. Without the latch the run aborted as soon as the
        temperature crossed target-hysteresis on its way up, so the
        water hovered at that threshold (~61C) and never reached the
        target - on/off cycling instead of heating to setpoint.

        The cheap flag gates the *start* of a run (so this also works
        with real price control, not just cheap_hours=24). A cheap-
        started run that is still heating up stops when its cheap
        window ends - that OFF is by design and is not the flutter
        this latch fixes. Only a force-started run (below min_temp
        in the force window) goes through to the target regardless
        of the cheap flag.
        """
        with self._lock:
            if temp >= self.target_temp:
                self._target_reached_since_start = True
            heating_up = self.heater_state == "on"
            run_was_force = self._run_was_force
            target_reached = self._target_reached_since_start
        if temp >= self.target_temp:
            return "off", "water reached target temp"
        if heating_up or not target_reached:
            # Heating up (or resumed after restart before the target
            # was ever reached in this process): go to the target.
            if cheap or run_was_force:
                return "on", "heating up to target temp"
            if heating_up:
                return "off", "cheap window ended"
        if temp < self.min_temp:
            hour = time.localtime().tm_hour
            if self._in_force_window(hour):
                return "on", "water below min temp (force window)"
        if cheap and temp < self.target_temp - self.hysteresis:
            return "on", "in cheap block, water below target"
        return "off", "water below min temp, outside force window" if temp < self.min_temp else "not in cheap block, water still ok"

    def _in_force_window(self, hour):
        """True when the emergency rule may fire (default 9:00-18:00)."""
        s, e = self.force_start_hour, self.force_end_hour
        if s <= e:
            return s <= hour < e
        return hour >= s or hour < e

    def _apply(self, decision, reason, force=False):
        now = time.time()
        with self._lock:
            # Minimum on/off guards protect the heating element from
            # short-cycling relay chatter. A manual override bypasses them.
            if decision == self.heater_state:
                return self.heater_state
            if not force:
                if decision == "on" and (now - self.last_state_change) < self.min_off_seconds:
                    return self.heater_state
                if decision == "off" and (now - self.last_state_change) < self.min_on_seconds:
                    return self.heater_state
                # Cooldown after a failed switch attempt: keep the old
                # state, the decision is re-evaluated on the next
                # temperature update instead of queueing a new Shelly
                # call on every update while the plug is unreachable.
                if now < self._next_switch_retry_after:
                    return self.heater_state

            prev_state = self.heater_state
            prev_change = self.last_state_change
            prev_force = self._run_was_force
            self._switch_generation += 1
            generation = self._switch_generation
            self.last_state_change = now
            self.heater_state = decision
            self.last_decision = reason
            self._run_was_force = decision == "on" and reason == "water below min temp (force window)"
            self._next_switch_retry_after = 0.0
            if self._executor is None:
                self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="shelly")
            executor = self._executor
        # Run the (potentially slow, up to http_timeout seconds) Shelly
        # HTTP call on the single worker thread so we never block the Kivy
        # UI thread that usually calls update_water_temp(). The state
        # above is optimistic; _switch_shelly rolls it back on failure
        # so the next update retries instead of believing a switch that
        # never happened (a failed OFF would leave the heater on).
        executor.submit(self._switch_shelly, decision, prev_state, prev_change, generation, prev_force)
        self._notify_ui()
        return decision

    def _switch_shelly(self, action, prev_state=None, prev_change=None, generation=None, prev_force=None):
        if not self.shelly_ip:
            err = "no shelly_ip configured"
            self._set_error(err)
            self._rollback_switch(action, prev_state, prev_change, generation, err, prev_force)
            return
        url = f"http://{self.shelly_ip}/relay/{self.shelly_relay}?turn={action}"
        try:
            with urllib.request.urlopen(url, timeout=self.http_timeout) as resp:
                body = resp.read().decode("utf-8", "replace")
            # If the plug reports its state, verify it matches the command.
            try:
                reported = json.loads(body).get("ison") if body else None
            except ValueError:
                reported = None
            if reported is not None and bool(reported) != (action == "on"):
                raise RuntimeError(f"shelly reported ison={reported} after turn={action}")
            self._set_error(None)
        except Exception as e:
            err = f"shelly {action} failed: {e}"
            self._set_error(err)
            self._rollback_switch(action, prev_state, prev_change, generation, err, prev_force)

    def _rollback_switch(self, action, prev_state, prev_change, generation, err, prev_force=None):
        """Undo the optimistic state update of a failed switch attempt."""
        if prev_state is None:
            return
        with self._lock:
            if self.heater_state != action:
                return  # a newer decision has superseded this attempt
            if generation is not None and generation != self._switch_generation:
                return
            self.heater_state = prev_state
            self.last_state_change = prev_change if prev_change is not None else 0.0
            if prev_force is not None:
                self._run_was_force = prev_force
            self.last_decision = f"switch to {action} failed: {err}"
            self._next_switch_retry_after = time.time() + 60.0
        self._notify_ui()

    def _set_error(self, err):
        with self._lock:
            self.last_error = err

    # ------------------------------------------------------------------ UI

    def set_ui_callback(self, callback):
        self.ui_callback = callback
        self._notify_ui()

    def _notify_ui(self):
        if self.ui_callback is None:
            return
        try:
            self.ui_callback(self.get_status())
        except Exception:
            pass

    def get_status(self):
        with self._lock:
            return {
                "enabled": self.enabled,
                "seuss_reachable": self.seuss_reachable,
                "last_error": self.last_error,
                "current_price": self.current_price,
                "in_cheap_block": self.in_cheap_block,
                "cheap_now": self._is_cheap_now(),
                "cheap_hours": self.cheap_hours,
                "cheap_hours_today": sorted(self._cheap_set) if self.cheap_hours > 0 else [],
                "avg_today": self.avg_today,
                "avg_tomorrow": self.avg_tomorrow,
                "prices_today": dict(self.prices_today or {}),
                "prices_tomorrow": dict(self.prices_tomorrow or {}),
                "colors_today": dict(self.colors_today or {}),
                "colors_tomorrow": dict(self.colors_tomorrow or {}),
                "hard_cap": self.hard_cap,
                "market": self.market,
                "timestamp": self.timestamp,
                "target_temp": self.target_temp,
                "min_temp": self.min_temp,
                "hysteresis": self.hysteresis,
                "force_start_hour": self.force_start_hour,
                "force_end_hour": self.force_end_hour,
                "heater_state": self.heater_state,
                "last_decision": self.last_decision,
                "override_until": self.override_until,
                "battery_soc_percent": self.battery_soc_percent,
                "battery_state": self.battery_state,
                "battery_capacity_wh": self.battery_capacity_wh,
            }