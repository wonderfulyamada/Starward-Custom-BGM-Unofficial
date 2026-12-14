"""Awakening v4 shadow runner. Existing BGM remains authoritative."""
import argparse
from datetime import datetime
import json
from pathlib import Path
import queue
import sys
import threading
import time
import zipfile

import numpy as np
from awakening_v4_core import InputLatch, Sampler, Timeline, attach_monitor
from run_awakening_v3 import FEATURES, predict, train, vector


class Shadow:
    def __init__(self, research, classifier, path, review=None):
        self.research, self.classifier, self.path = research, classifier, Path(path)
        self.review = review
        self.latch = InputLatch()
        self.sampler = Sampler(self.latch)
        self.timelines = {mode: Timeline(mode) for mode in ("rules", "model")}
        self.tracking = None
        self.jobs = queue.Queue(1)
        self.transitions = queue.Queue(128)
        self.stop = threading.Event()
        self.hook_lock = threading.RLock()
        self.rows = self.dropped = self.errors = self.transition_drops = 0
        self.review_frames = self.review_bytes = self.invalid_features = 0
        self.waiting_rows = self.active_rows = 0
        self.waiting_state = None
        self.waiting_last = None
        self.waiting_go_max = 0.0
        self.failure = None
        self.hook_failure = None
        self.thread = threading.Thread(target=self.work, daemon=True, name="AwakeningV4")
        self.thread.start()

    def step(self, frame, timestamp, state, scores, burst):
        with self.hook_lock:
            try:
                self._step(frame, timestamp, state, scores, burst)
            except Exception as exc:
                self.disable_hook(exc)
        return None

    def disable_hook(self, exc):
        if self.hook_failure is None:
            self.hook_failure = type(exc).__name__
            self.latch.configure(reset=True)
            print("AWAKENING V4 HOOK DISABLED:", self.hook_failure, file=sys.stderr, flush=True)

    def _step(self, frame, timestamp, state, scores, burst):
        if self.stop.is_set() or self.failure or self.hook_failure:
            return None
        row = self.sampler.select(timestamp, state, self.tracking == self.sampler.match)
        if row is None and state.state in (state.IDLE, state.RESULT):
            if self.waiting_state is not state:
                self.waiting_state = state
                self.waiting_last = None
                self.waiting_go_max = 0.0
            self.waiting_go_max = max(self.waiting_go_max, float(getattr(scores, "go", 0.0)))
            if self.waiting_last is None or timestamp-self.waiting_last >= 1.0:
                gate = getattr(state, "_start_recovery", None)
                row = dict(t=float(timestamp), match=0, state=str(state.state), phase="waiting",
                           armed=False, episode=None, input_t=None,
                           go_peak=self.waiting_go_max,
                           go_threshold=getattr(state, "cfg", {}).get("go_threshold"),
                           hint_t=getattr(gate, "hint_at", None),
                           recovery_hud_count=getattr(gate, "count", 0))
                self.waiting_last = timestamp
                self.waiting_go_max = 0.0
        elif row is not None:
            self.waiting_state = None
            row["phase"] = "battle"
        if row is not None:
            row.update(legacy_hud=bool(getattr(burst, "hud_observable", False)),
                       legacy_glow=getattr(burst, "glow_classification", None),
                       legacy_gauge=getattr(burst, "gauge_level", None))
            try:
                self.jobs.put_nowait((frame, row))
            except queue.Full:
                try:
                    self.jobs.get_nowait()
                    self.dropped += 1
                except queue.Empty:
                    pass
                try:
                    self.jobs.put_nowait((frame, row))
                except queue.Full:
                    self.dropped += 1
        return None

    def after_update(self, timestamp, state, previous, scores, burst):
        with self.hook_lock:
            try:
                self._after_update(timestamp, state, previous, scores, burst)
            except Exception as exc:
                self.disable_hook(exc)

    def _after_update(self, timestamp, state, previous, scores, burst):
        if self.stop.is_set() or self.failure or self.hook_failure:
            return
        if previous in (state.IDLE, state.RESULT) and state.state in (state.BATTLE, state.READY, state.AWAKENING):
            self.sampler.boundary(state)
        if previous != state.state:
            try:
                self.transitions.put_nowait(dict(type="legacy_transition", t=float(timestamp),
                                                match=self.sampler.match, before=str(previous), after=str(state.state)))
            except queue.Full:
                self.transition_drops += 1
        self.sampler.boundary(state)

    def analyze(self, frame, row):
        started = time.perf_counter()
        row["model_status"] = "disabled" if self.classifier is None else "unavailable"
        v = None
        try:
            obs, detail = self.research.analyze(frame)
            v = vector(detail["scores"])
            row.update(scores=detail["scores"], presentation=detail["presentation"],
                       owner_candidate=detail["owner_candidate"], gauge=obs["gauge"],
                       hud_visible=obs["hud_visible"], reason=detail.get("reason"),
                       source_shape=detail.get("source_shape"))
            if v is None:
                self.invalid_features += 1
        except Exception as exc:
            self.errors += 1
            row["error_type"] = type(exc).__name__
        if self.classifier is not None and v is not None and not row.get("error_type"):
            try:
                row["local_model_score"] = predict(self.classifier, v)
                row["model_status"] = "scored"
            except Exception as exc:
                self.errors += 1
                row["model_error_type"] = type(exc).__name__
                row["model_status"] = "error"
        row["events"] = {}
        if row.get("phase") != "waiting":
            for mode, timeline in self.timelines.items():
                if mode == "model" and self.classifier is None:
                    continue
                row["events"][mode] = timeline.step(row)
            self.tracking = row["match"] if any(t.started is not None for t in self.timelines.values()) else None
        row["duration_ms"] = round((time.perf_counter()-started)*1000, 3)
        row["queue_age_ms"] = round(max(0., time.perf_counter()-row["t"])*1000, 3)
        row["dropped"] = self.dropped

    def save_review(self, archive, frame, row):
        # Optional local-only source evidence; do not include in shared diagnostic ZIP.
        if archive is None or self.review_frames >= 1200 or self.review_bytes >= 100_000_000:
            return
        import cv2
        ok, encoded = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 80])
        if not ok:
            return
        data = encoded.tobytes()
        if self.review_bytes+len(data) > 100_000_000:
            return
        name = f"match-{row['match']:04}-t-{row['t']:.6f}.jpg"
        archive.writestr(name, data)
        row["local_review_frame"] = name
        self.review_bytes += len(data)
        self.review_frames += 1

    def work(self):
        archive = None
        try:
            if self.review is not None:
                archive = zipfile.ZipFile(self.review, "x", zipfile.ZIP_STORED)
            with self.path.open("a", encoding="utf8", buffering=1) as f:
                def write(row):
                    line = json.dumps(row, allow_nan=False, separators=(",", ":"))+"\n"
                    if f.tell()+len(line.encode("utf8"))+1 > 20_000_000:
                        raise RuntimeError("diagnostic size limit reached")
                    f.write(line)
                while True:
                    for event in self.latch.drain():
                        write(event)
                    if self.stop.is_set() and self.jobs.empty() and self.transitions.empty():
                        break
                    for _ in range(128):
                        try:
                            event = self.transitions.get_nowait()
                        except queue.Empty:
                            break
                        write(event)
                    try:
                        frame, row = self.jobs.get(timeout=.1)
                    except queue.Empty:
                        continue
                    self.analyze(frame, row)
                    if archive is not None:
                        self.save_review(archive, frame, row)
                    write(row)
                    self.rows += 1
                    if row.get("phase") == "waiting":
                        self.waiting_rows += 1
                    else:
                        self.active_rows += 1
        except Exception as exc:
            self.failure = type(exc).__name__
            print("AWAKENING V4 RECORDING STOPPED:", self.failure, file=sys.stderr, flush=True)
        finally:
            if archive is not None:
                archive.close()

    def close(self):
        with self.hook_lock:
            self.stop.set()
            self.latch.configure(reset=True)
        self.thread.join(5)
        return not self.thread.is_alive()

    def summary(self, joined):
        return dict(rows=self.rows, waiting_rows=self.waiting_rows, active_rows=self.active_rows,
                    dropped=self.dropped, errors=self.errors,
                    transition_drops=self.transition_drops, invalid_features=self.invalid_features,
                    input_edges=self.latch.seq, input_overwrites=self.latch.overwrites,
                    input_faults=self.latch.faults, input_journal_drops=self.latch.journal_drops,
                    hook_failure=self.hook_failure, worker_failure=self.failure, worker_joined=joined,
                    review_frames=self.review_frames, review_bytes=self.review_bytes,
                    model_enabled=self.classifier is not None, mode="shadow")


def launch(frames, model_file=None, review_frames=False, recover_start=False):
    import main
    from gamepad_input import _GamepadMonitor
    from bgm_research_v2.model import ResearchModel
    if not hasattr(main, "VisualBridge"):
        raise RuntimeError("installed devkit bridge required")
    classifier = None
    if model_file is not None:
        classifier = json.loads(Path(model_file).read_text(encoding="utf8"))["model"]
        predict(classifier, np.zeros(len(FEATURES)))
    research = ResearchModel(frames)
    out = Path(__file__).resolve().parent / "diagnostics"
    out.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    log = out / f"awakening-v4-{stamp}.jsonl"
    status = out / f"awakening-v4-{stamp}.json"
    review = out / f"awakening-v4-LOCAL-REVIEW-{stamp}.zip" if review_frames else None
    with log.open("x", encoding="utf8") as f:
        f.write(json.dumps(dict(type="session_start", session=stamp, mode="shadow", model=classifier is not None))+"\n")
    shadow = Shadow(research, classifier, log, review)
    restore = attach_monitor(shadow.latch, _GamepadMonitor)
    previous = main.VisualBridge
    class Factory:
        @staticmethod
        def from_env():
            return shadow
    main.VisualBridge = Factory
    print("AWAKENING V4 DIAGNOSTICS READY:", log, flush=True)
    if review:
        print("LOCAL REVIEW ONLY (may contain visible game/overlay data):", review, flush=True)
    restore_recovery = lambda: None
    try:
        if recover_start:
            from battle_start_recovery import install
            from state_machine import BattleStateMachine
            restore_recovery = install(main, BattleStateMachine)
            print("BATTLE START RECOVERY ENABLED", flush=True)
        from gui import launch as gui_launch
        gui_launch(debug=True)
    finally:
        restore_recovery()
        main.VisualBridge = previous
        restore()
        joined = shadow.close()
        data = shadow.summary(joined)
        data["session"] = stamp
        data["start_recovery_enabled"] = recover_start
        status.write_text(json.dumps(data, indent=2), encoding="utf8")
        if joined:
            archive = out / f"awakening-v4-session-{stamp}.zip"
            with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED) as z:
                z.write(log, log.name)
                z.write(status, status.name)
            print("AWAKENING V4 SESSION:", archive, data, flush=True)
        else:
            print("Worker still running; raw logs retained.", file=sys.stderr, flush=True)
    return 0 if (joined and shadow.active_rows and not shadow.failure and not shadow.hook_failure
                 and not shadow.errors and not shadow.transition_drops and not shadow.latch.journal_drops
                 and not shadow.latch.faults) else 2


def main_cli():
    p = argparse.ArgumentParser(description=__doc__)
    research = Path.home() / "Documents/Codex/2026-12-02/project-starward-custom-bgm-unofficial-working"
    p.add_argument("--frames", type=Path, default=research/"work/unified-diagnostic-session-20261202-03/capture/frames")
    p.add_argument("--labels", type=Path, default=research/"outputs/starward-session-analysis/manual-visual-labels.jsonl")
    p.add_argument("--model", type=Path)
    p.add_argument("--train", action="store_true")
    p.add_argument("--recover-start", action="store_true", help="enable guarded battle-start HUD recovery")
    p.add_argument("--review-frames", action="store_true", help="save a separate local-only bounded review ZIP")
    a = p.parse_args()
    if a.train:
        output = a.model or Path(__file__).resolve().parent/"diagnostics/awakening-v4-candidate.json"
        train(a.frames, a.labels, output)
        return 0
    return launch(a.frames, a.model, a.review_frames, a.recover_start)


if __name__ == "__main__":
    raise SystemExit(main_cli())
