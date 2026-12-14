"""Awakening-only shadow evidence. No playback or input injection."""
from collections import deque
from threading import RLock
import math
import time

ARM_SECONDS = 2.0
ONSET_GAP = 0.65
END_GAP = 1.0
LOST_SECONDS = 5.0
MAX_TRACK_SECONDS = 60.0


class InputLatch:
    """Monitor-thread, per-device chord edges; never infer an edge on attach."""
    def __init__(self):
        self.lock = RLock()
        self.required = frozenset()
        self.grace = .25
        self.devices = {}
        self.last_feed = None
        self.events = deque(maxlen=128)
        self.journal = deque(maxlen=512)
        self.journal_drops = 0
        self.match = None
        self.seq = 0
        self.overwrites = 0
        self.faults = 0

    def configure(self, required=(), grace=.25, reset=False, match=None):
        keys = frozenset(required)
        grace = max(0., min(2., float(grace)))
        with self.lock:
            if reset or keys != self.required or grace != self.grace or match != self.match:
                self.required, self.grace, self.match = keys, grace, match
                self.devices.clear()
                self.events.clear()
                self.last_feed = None

    def fault(self):
        with self.lock:
            self.faults += 1
            self.devices.clear()
            self.events.clear()
            self.last_feed = None

    def feed(self, now, snapshots, edges):
        """Edges are in SDL queue order; times are monitor-observed, not hardware timestamps."""
        with self.lock:
            if not self.required:
                return
            if self.last_feed is not None and (now < self.last_feed or now-self.last_feed > .25):
                self.devices.clear()
                self.events.clear()
            self.last_feed = now
            for device in tuple(self.devices):
                if device not in snapshots:
                    del self.devices[device]
            new = set()
            for device, held in snapshots.items():
                if device not in self.devices:
                    # Wait for release after attaching/configuring while held.
                    self.devices[device] = [set(held), {}, bool(self.required & held), False]
                    new.add(device)

            def apply(device, button, down):
                held, times, blocked, latched = self.devices[device]
                if down:
                    if button in held:
                        return
                    held.add(button)
                    if button in self.required:
                        times[button] = now
                else:
                    held.discard(button)
                    times.pop(button, None)
                    if button in self.required:
                        latched = False
                if blocked and not (self.required & held):
                    blocked = False
                if (not blocked and not latched and self.required <= held
                        and self.required <= times.keys()):
                    ticks = [times[b] for b in self.required]
                    if max(ticks)-min(ticks) <= self.grace + 1e-9:
                        self.seq += 1
                        if len(self.events) == self.events.maxlen:
                            self.overwrites += 1
                        self.events.append((self.seq, now))
                        if len(self.journal) == self.journal.maxlen:
                            self.journal_drops += 1
                        self.journal.append(dict(type="input_edge", match=self.match, episode=self.seq, t=now))
                        latched = True
                self.devices[device][2:] = [blocked, latched]

            for device, button, down in edges:
                if device in self.devices and device not in new:
                    apply(device, button, down)
            # Reconcile missing events with current physical states.
            for device, actual in snapshots.items():
                if device in new:
                    continue
                held = set(self.devices[device][0])
                for b in held-actual:
                    apply(device, b, False)
                for b in actual-held:
                    apply(device, b, True)

    def drain(self):
        with self.lock:
            items = list(self.journal)
            self.journal.clear()
            return items

    def latest(self, timestamp):
        with self.lock:
            if self.last_feed is None or timestamp-self.last_feed > .25:
                return None
            return next((e for e in reversed(self.events)
                         if 0 <= timestamp-e[1] <= ARM_SECONDS), None)


def attach_monitor(latch, monitor_class, clock=time.perf_counter):
    """Hook only the research launcher; preserve existing SDL and GUI behavior."""
    original = monitor_class._publish

    def publish(self, pygame, joysticks, events):
        now = clock()
        original(self, pygame, joysticks, events)
        try:
            snapshots = {}
            for joystick in joysticks:
                ident = joystick.get_instance_id()
                snapshots[ident] = set()
            _, sources = self.read()
            for button, devices in sources.items():
                for device in devices:
                    ident = device.get("instance_id")
                    if ident in snapshots:
                        snapshots[ident].add(button)
            edges = []
            for event in events:
                if event.type in (pygame.JOYBUTTONDOWN, pygame.JOYBUTTONUP):
                    ident = getattr(event, "instance_id", None)
                    button = getattr(event, "button", None)
                    if ident in snapshots and type(button) is int:
                        edges.append((ident, button, event.type == pygame.JOYBUTTONDOWN))
            latch.feed(now, snapshots, edges)
        except Exception:
            latch.fault()
    monitor_class._publish = publish

    def restore():
        if monitor_class._publish is publish:
            monitor_class._publish = original
    return restore


class Sampler:
    def __init__(self, latch):
        self.latch = latch
        self.match = 0
        self.state = None
        self.active = False
        self.last = None
        self.arm = None
        self.config = None

    def boundary(self, state):
        active = state.state in (state.BATTLE, state.READY, state.AWAKENING)
        active = active and not getattr(state, "_visual_match_closed", False)
        if not active:
            if self.active:
                self.latch.configure(reset=True)
            self.active, self.arm, self.last, self.config = False, None, None, None
        elif not self.active or self.state is not state:
            self.match += 1
            self.active, self.arm, self.last, self.config = True, None, None, None
        self.state = state
        if not active:
            return False
        assist = getattr(state, "input_assist", None)
        cfg = getattr(assist, "cfg", {})
        keys = tuple(sorted(assist.buttons)) if getattr(assist, "enabled", False) else ()
        grace = float(cfg.get("gamepad_awakening_grace_ms", 250))/1000
        config = (keys, grace)
        if config != self.config:
            self.latch.configure(keys, grace, reset=True, match=self.match)
            self.config, self.arm = config, None
        return True

    def select(self, t, state, tracking=False):
        if not self.boundary(state):
            return None
        event = self.latch.latest(t) if self.config[0] else None
        fresh = event is not None and event != self.arm
        if fresh:
            self.arm = event
        armed = self.arm is not None and 0 <= t-self.arm[1] <= ARM_SECONDS
        period = .05 if armed else .20 if tracking or state.state == state.AWAKENING else .5
        if self.last is not None and (t <= self.last or (not fresh and t-self.last+1e-9 < period)):
            return None
        self.last = t
        return dict(t=float(t), match=self.match, state=str(state.state), armed=armed,
                    episode=self.arm[0] if self.arm else None,
                    input_t=self.arm[1] if self.arm else None)


class Timeline:
    """Independent rule and model candidates. LOST is not an END assertion."""
    def __init__(self, mode):
        self.mode = mode
        self.match = None
        self.last = None
        self.pending = None
        self.count = 0
        self.consumed = None
        self.started = None
        self.last_activity = None
        self.active_seen = False
        self.cutin_cleared = False
        self.end_count = 0

    def step(self, row):
        t, match, episode = row["t"], row["match"], row["episode"]
        if self.match != match:
            self.__init__(self.mode)
            self.match = match
        if self.last is not None and t <= self.last:
            return []
        gap = math.inf if self.last is None else t-self.last
        self.last = t
        valid_local = (row.get("presentation") == "awakening" and row.get("owner_candidate") == "local"
                       and not row.get("error_type"))
        # ML may veto a rule candidate, never silently fall back if unavailable.
        if self.mode == "model":
            valid_local = valid_local and row.get("model_status") == "scored" and row.get("local_model_score", 0) >= .70
        onset = bool(row["armed"] and episode is not None and episode != self.consumed and valid_local
                     and (self.started is None or self.cutin_cleared))
        if not onset or gap > ONSET_GAP or self.pending != episode:
            self.count = 0
        self.pending = episode if onset else None
        if onset:
            self.count += 1
        result = []
        if self.count >= 2:
            if self.started is not None:
                result.append("TRACKING_LOST")
            result.append("START")
            self.started, self.last_activity = t, t
            self.consumed, self.active_seen, self.end_count = episode, False, 0
            self.cutin_cleared = False
            self.pending, self.count = None, 0
            return result
        if self.started is None:
            return result
        visible = (row.get("hud_visible") is True and row.get("legacy_hud") is True
                   and row.get("presentation") == "unknown" and not row.get("error_type"))
        if visible:
            self.cutin_cleared = True
        gauge, glow = row.get("gauge"), row.get("legacy_glow")
        # Glow alone is an alternative observation when OCR misses the positive number.
        activity = visible and (glow == "PRESENT" or (type(gauge) is int and 0 < gauge <= 100))
        if activity:
            self.active_seen = True
            self.last_activity = t
        zero = visible and type(gauge) is int and gauge == 0 and glow == "ABSENT"
        if gap > END_GAP or not zero or t-self.started < 1.5:
            self.end_count = 0
        else:
            self.end_count += 1
        if self.end_count >= 3 and self.active_seen:
            result.append("END")
        elif (self.end_count >= 3 and t-self.started >= 3.0 and not self.active_seen
              or t-self.last_activity >= LOST_SECONDS or t-self.started >= MAX_TRACK_SECONDS):
            result.append("TRACKING_LOST")
        if result:
            self.started, self.last_activity = None, None
            self.end_count, self.active_seen = 0, False
        return result
