"""Conservative GO-miss recovery, opt-in by diagnostic launcher only."""
from functools import wraps
import math

HINT_TTL = 90.0
PROBE_PERIOD = .20
MAX_GAP = .60
MIN_HUD_SECONDS = 1.0
MIN_SAMPLES = 5
RECALIBRATE_SECONDS = 8.0
CLEAR_EVENTS = frozenset(("LOBBY", "BATTLE_END", "BATTLE_START",
                          "MATCH_MATCHING", "MATCH_CONFIRMING", "MATCH_CONFIRMED"))


class StartEvidence:
    def __init__(self):
        self.hint_at = None
        self.first = self.last = self.last_probe = None
        self.count = 0
        self.invalid_since = None

    def clear(self):
        self.__init__()

    def event(self, t, event, waiting):
        if event in CLEAR_EVENTS or not waiting:
            self.clear()
        elif event == "BATTLE_HINT":
            # A duplicate signal cannot keep extending one pending window.
            if self.hint_at is None:
                self.hint_at = t

    def eligible(self, t):
        return self.hint_at is not None and 0 <= t-self.hint_at <= HINT_TTL

    def due(self, t):
        if not self.eligible(t):
            return False
        if self.last_probe is not None and t-self.last_probe < PROBE_PERIOD-1e-9:
            return False
        self.last_probe = t
        return True

    def retry_calibration(self, t, valid):
        if valid:
            self.invalid_since = None
            return False
        if self.invalid_since is None:
            self.invalid_since = t
        if t-self.invalid_since >= RECALIBRATE_SECONDS:
            self.invalid_since = t
            return True
        return False

    def observe(self, t, valid):
        if not self.eligible(t) or not valid:
            self.first = self.last = None
            self.count = 0
            return False
        if self.last is not None and t <= self.last:
            return False
        if self.last is None or t-self.last > MAX_GAP:
            self.first, self.count = t, 0
        self.last = t
        self.count += 1
        return self.count >= MIN_SAMPLES and t-self.first+1e-9 >= MIN_HUD_SECONDS


def waiting(state):
    return state.state in (state.IDLE, state.RESULT) and not getattr(state, "_visual_match_closed", False)


def hud_evidence(burst, geometry):
    gauge = getattr(burst, "gauge_level", None)
    return (geometry is not None and getattr(burst, "classification", None) == "normal"
            and getattr(burst, "hud_observable", False) is True
            and not getattr(burst, "cut_in_detected", False)
            and isinstance(gauge, (int, float)) and not isinstance(gauge, bool)
            and math.isfinite(gauge) and 0 <= gauge <= 1)


def evidence_for(state):
    if not hasattr(state, "_start_recovery"):
        state._start_recovery = StartEvidence()
    return state._start_recovery


def install(main, state_class):
    """Wrap only the launcher process. Restore both hooks on exit."""
    original_event = state_class.handle_log_event
    original_frame = main.process_frame

    @wraps(original_event)
    def handle_event(state, t, event):
        result = original_event(state, t, event)
        evidence_for(state).event(t, event, waiting(state))
        return result

    @wraps(original_frame)
    def process_frame(frame, timestamp, cfg, detector, state, show_debug):
        gate = evidence_for(state)
        # Keep the original GO/result/awakening handling authoritative.
        result = original_frame(frame, timestamp, cfg, detector, state, show_debug)
        if not waiting(state):
            gate.clear()
            state._start_probe_token = None
            return result
        if getattr(state, "_start_recovery_failed", False):
            return result
        logger = getattr(state, "diagnostic_logger", None)
        try:
            if not gate.eligible(timestamp):
                if getattr(state, "_start_probe_token", None) is not None:
                    detector.reset_burst_calibration()
                    state._start_probe_token = None
                if gate.hint_at is not None and logger and not getattr(gate, "expiry_logged", False):
                    logger.info("battle_recovery rejected reason=hint_expired")
                    gate.expiry_logged = True
                return result
            if getattr(state, "_start_probe_token", None) != gate.hint_at:
                detector.reset_burst_calibration()
                state._start_probe_token = gate.hint_at
                if logger:
                    logger.info("battle_recovery armed hint_t=%.3f", gate.hint_at)
            if not gate.due(timestamp):
                return result
            burst = detector.burst_metrics(frame, calibrate=True, mode="idle")
            geometry = detector.burst_geometry
            valid = hud_evidence(burst, geometry)
            confirmed = gate.observe(timestamp, valid)
            if gate.retry_calibration(timestamp, valid):
                detector.reset_burst_calibration()
                if logger:
                    logger.info("battle_recovery recalibrate reason=prolonged_invalid_hud")
            if logger:
                logger.info("battle_recovery probe hint_age=%.3f hud=%s classification=%s gauge=%s geometry=%s consecutive=%s confirmed=%s",
                            timestamp-gate.hint_at, getattr(burst,"hud_observable",False),
                            getattr(burst,"classification",None), getattr(burst,"gauge_level",None),
                            geometry is not None, gate.count, confirmed)
        except Exception:
            state._start_recovery_failed = True
            if logger:
                logger.exception("battle_recovery disabled; legacy recognition unchanged")
            return result
        if confirmed and waiting(state):
            # Reuse the supported BATTLE_START transition and its event delivery.
            previous = state.state
            if logger:
                logger.info("battle_recovery accepted source=hint_and_stable_hud")
            state.handle_log_event(timestamp, "BATTLE_START")
            gate.clear()
            state._start_probe_token = None
            bridge = getattr(state, "_bgm_visual_bridge", None)
            if bridge is not None:
                bridge.after_update(timestamp, state, previous, None, burst)
        return result

    state_class.handle_log_event = handle_event
    main.process_frame = process_frame

    def restore():
        if state_class.handle_log_event is handle_event:
            state_class.handle_log_event = original_event
        if main.process_frame is process_frame:
            main.process_frame = original_frame
    return restore
