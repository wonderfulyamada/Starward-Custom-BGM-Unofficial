"""Awakening-only v3 candidate: bounded shadow sampling and supervised replay.
No audio calls, no game input injection, no automatic training labels or promotion.
"""
from __future__ import annotations
import argparse
from datetime import datetime
import json
import math
from pathlib import Path
import queue
import sys
import threading
import time
import zipfile

import numpy as np

FEATURES = ("diagonal_text", "side_orange", "side_gray", "horizontal_red",
            "horizontal_yellow", "enemy_word", "motion_word")
THRESHOLD = 0.70
SCHEMA = "awakening-v3-geometry-1"


def vector(scores):
    try:
        v = np.array([float(scores[k]) for k in FEATURES], dtype=np.float64)
        if np.isfinite(v).all() and ((v >= 0) & (v <= 1.00001)).all():
            return np.clip(v, 0, 1)
    except (KeyError, TypeError, ValueError, OverflowError):
        pass
    return None


def sigmoid(x):
    return 1 / (1 + np.exp(-np.clip(x, -40, 40)))


def fit(x, y):
    x, y = np.asarray(x, dtype=float), np.asarray(y, dtype=int)
    if x.shape != (len(y), len(FEATURES)) or set(y.tolist()) != {0, 1}:
        raise ValueError("both classes and all seven features required")
    if not np.isfinite(x).all() or not ((x >= 0) & (x <= 1)).all():
        raise ValueError("invalid feature data")
    mean, scale = x.mean(axis=0), np.maximum(x.std(axis=0), .03)
    z = (x - mean) / scale
    # Class-balanced, L2-regularized logistic regression, CPU only.
    weights = np.where(y == 1, .5 / sum(y == 1), .5 / sum(y == 0))
    w, b = np.zeros(x.shape[1]), 0.
    for _ in range(600):
        err = (sigmoid(z @ w + b) - y) * weights
        w -= .1 * (z.T @ err + .03 * w)
        b -= .1 * err.sum()
    return {"schema": SCHEMA, "features": list(FEATURES), "mean": mean.tolist(),
            "scale": scale.tolist(), "weights": w.tolist(), "bias": float(b),
            "threshold": THRESHOLD}


def predict(model, v):
    if model["schema"] != SCHEMA or model["features"] != list(FEATURES):
        raise ValueError("incompatible model")
    mean, scale, w = [np.asarray(model[k], dtype=float) for k in ("mean", "scale", "weights")]
    b = float(model["bias"])
    if any(a.shape != (len(FEATURES),) or not np.isfinite(a).all() for a in (mean, scale, w)):
        raise ValueError("invalid model parameters")
    if (scale < .03 - 1e-12).any() or not math.isfinite(b) or model["threshold"] != THRESHOLD:
        raise ValueError("invalid model scale or threshold")
    return float(sigmoid(((v - mean) / scale) @ w + b))


def label(row):
    if row.get("cutin_visible") == "negative":
        return 0
    if row.get("cutin_visible") == "positive":
        owner = row.get("cutin_owner")
        if owner in ("local", "enemy", "partner"):
            return int(owner == "local")
    return None


def metrics(y, pred):
    return dict(tp=sum(a == b == 1 for a, b in zip(y, pred)),
                tn=sum(a == b == 0 for a, b in zip(y, pred)),
                fp=sum(a == 0 and b == 1 for a, b in zip(y, pred)),
                fn=sum(a == 1 and b == 0 for a, b in zip(y, pred)))


def train(frames, labels, destination):
    from bgm_research_v2.model import ResearchModel, REFERENCE_GROUPS, normalize_frame
    from bgm_research_v2.gauge_reader import load_frame
    labels = Path(labels)
    rows, seen = [], set()
    excluded_unassigned = 0
    for line in labels.read_text(encoding="utf-8-sig").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        y = label(row)
        if y is None:
            continue
        group, name = row["evaluation_group"], row["frame_id"]
        if group == "unassigned":
            excluded_unassigned += 1
            continue
        if group not in REFERENCE_GROUPS or not (name.startswith("frame-") and
                len(name) == 18 and name[6:14].isdigit() and name.endswith(".png")):
            raise ValueError("unexpected research group or frame id")
        if name in seen:
            raise ValueError("duplicate labeled frame")
        seen.add(name)
        rows.append((group, y, name))
    groups = sorted({r[0] for r in rows})
    if len(groups) < 2:
        raise ValueError("need at least two separate evaluation groups")
    destination = Path(destination)
    if destination.exists():
        raise FileExistsError("candidate already exists; choose a new --model filename")
    def extract(exclude):
        research = ResearchModel(frames, exclude_group=exclude)
        result = []
        for group, y, name in rows:
            frame = normalize_frame(load_frame(Path(frames) / name))
            if frame is None:
                continue
            sampled = frame[::32, ::32]
            if int(sampled.max()) - int(sampled.min()) < 5:
                continue
            presentation, owner, scores = research.geometry.classify(frame)
            v = vector(scores)
            if v is not None:
                result.append((group, y, v, int(presentation == "awakening" and owner == "local")))
        return result
    report = {"scope": "historical same-capture group holdout, not independent match validation",
              "unit": "labeled frame, not event", "labeled": len(rows),
              "excluded_unassigned": excluded_unassigned, "folds": []}
    for group in groups:
        # All training and validation features use only the other groups' references.
        # The held-out group's geometry templates never enter this fold.
        fold = extract(group)
        tr, va = [r for r in fold if r[0] != group], [r for r in fold if r[0] == group]
        if {r[1] for r in tr} != {0, 1} or not va:
            report["folds"].append({"group": group, "skipped": "missing usable validation or training class"})
            continue
        model = fit([r[2] for r in tr], [r[1] for r in tr])
        truth = [r[1] for r in va]
        report["folds"].append({"group": group, "n": len(va),
            "unusable_validation": sum(r[0] == group for r in rows) - len(va),
            "baseline": metrics(truth, [r[3] for r in va]),
            "candidate": metrics(truth, [int(predict(model, r[2]) >= THRESHOLD) for r in va])})
        print("Completed holdout:", group, flush=True)
    final = extract(None)
    model = fit([r[2] for r in final], [r[1] for r in final])
    report["usable"] = len(final)
    report["unusable_labeled_frames"] = len(rows) - len(final)
    report["limitation"] = "Historical groups and rules were developed on the same capture. Scores are not calibrated probabilities; verify independent matches and event timing before promotion."
    destination.parent.mkdir(exist_ok=True)
    with destination.open("x", encoding="utf8") as f:
        json.dump({"model": model, "report": report}, f, indent=2, allow_nan=False)
    print(json.dumps(report, indent=2), flush=True)


class Sampler:
    """Only schedule capture frames; no model or disk work on the capture thread."""
    def __init__(self):
        self.match = 0
        self.state_object = None
        self.in_match = False
        self.last = None
        self.armed_until = -math.inf
        self.prev_signal = False
        self.last_activation = None
        self.episode = 0

    def select(self, t, state, candidate_match=None):
        active = state.state in (state.BATTLE, state.READY, state.AWAKENING)
        active = active and not getattr(state, "_visual_match_closed", False)
        if state is not self.state_object or not active:
            self.state_object = state
            self.in_match, self.prev_signal = False, False
            self.last, self.armed_until = None, -math.inf
            self.last_activation = None
        if not active:
            return None
        if not self.in_match:
            self.match += 1
            self.in_match = True
        assist = getattr(state, "input_assist", None)
        enabled = bool(getattr(assist, "enabled", False))
        held = enabled and bool(getattr(assist, "active", False))
        recent = enabled and bool(getattr(assist, "recent", False))
        signal = held or recent
        marker = getattr(assist, "last_combo_activation", None)
        if signal and (not self.prev_signal or (marker is not None and marker != self.last_activation)):
            self.armed_until = t + 2.0
            self.episode += 1
        self.last_activation = marker
        self.prev_signal = signal
        armed = t <= self.armed_until
        tracking = state.state == state.AWAKENING or candidate_match == self.match
        period = .05 if armed else .20 if tracking else .5
        if self.last is not None and t >= self.last and t - self.last + 1e-9 < period:
            return None
        self.last = t
        return {"t": float(t), "match": self.match, "state": str(state.state),
                "input_held": held, "input_recent": recent, "armed": armed,
                "episode": self.episode}


class TemporalEvidence:
    """Independent candidate timeline; uncertain frames cannot prove an end."""
    def __init__(self):
        self.match = None
        self.episode = None
        self.last = None
        self.local_count = self.end_count = 0
        self.started = None
        self.positive_gauge = False
        self.consumed = None

    def step(self, row):
        t, match, episode = row["t"], row["match"], row["episode"]
        if match != self.match:
            self.__init__()
            self.match = match
        if episode != self.episode:
            self.episode = episode
            self.local_count = 0
        if self.last is not None and t <= self.last:
            self.local_count = self.end_count = 0
            return None
        gap = math.inf if self.last is None else t - self.last
        if gap > .35:
            self.local_count = 0
        if gap > .8:
            self.end_count = 0
        self.last = t
        if self.started is None:
            scores = row.get("scores", {})
            owner = row.get("owner_candidate")
            presentation = row.get("presentation")
            foreign = owner in ("enemy", "partner") or presentation == "partner_motion"
            score = row.get("local_model_score")
            fixed = presentation == "awakening" and owner == "local"
            learned = score is not None and score >= THRESHOLD and scores.get("diagonal_text", 0) >= .55
            local = row["armed"] and episode != self.consumed and not foreign and (fixed if score is None else learned)
            self.local_count = self.local_count + 1 if local else 0
            if self.local_count >= 2:
                self.started, self.consumed = t, episode
                self.positive_gauge = False
                self.local_count = self.end_count = 0
                return "START_CANDIDATE"
            return None
        visible = (row.get("hud_visible") is True and row.get("legacy_hud") is True
                   and row.get("presentation") == "unknown")
        gauge = row.get("gauge")
        if visible and type(gauge) is int and gauge > 0:
            self.positive_gauge = True
        end = (visible and self.positive_gauge and t - self.started >= 1.5
               and type(gauge) is int and gauge == 0 and row.get("legacy_glow") == "ABSENT")
        self.end_count = self.end_count + 1 if end else 0
        if self.end_count >= 3:
            self.started = None
            self.end_count = 0
            return "END_CANDIDATE"
        return None


class Shadow:
    def __init__(self, model, classifier, path):
        self.model, self.classifier, self.path = model, classifier, Path(path)
        self.sampler = Sampler()
        self.timeline = TemporalEvidence()
        self.candidate_match = None
        self.jobs = queue.Queue(maxsize=1)
        self.transitions = queue.Queue(maxsize=128)
        self.transition_drops = 0
        self.stop = threading.Event()
        self.rows = self.dropped = self.errors = 0
        self.failure = None
        self.thread = threading.Thread(target=self.work, daemon=True, name="AwakeningV3")
        self.thread.start()

    def step(self, frame, timestamp, state, scores, burst):
        if self.failure is not None or self.stop.is_set():
            return None
        row = self.sampler.select(timestamp, state, self.candidate_match)
        if row is not None:
            row["legacy_classification"] = getattr(burst, "classification", None)
            row["legacy_glow"] = getattr(burst, "glow_classification", None)
            row["legacy_hud"] = bool(getattr(burst, "hud_observable", False))
            # main.run_window owns a fresh frame each iteration; this worker
            # never mutates it. Queue has at most one pending frame.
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
        return None  # Always preserve legacy playback and non-awakening logic.

    def after_update(self, timestamp, state, previous, scores, burst):
        if previous != state.state and not self.stop.is_set() and self.failure is None:
            try:
                self.transitions.put_nowait({"type": "legacy_transition", "t": float(timestamp),
                                             "from": str(previous), "to": str(state.state)})
            except queue.Full:
                self.transition_drops += 1

    def work(self):
        try:
            with self.path.open("a", encoding="utf8", buffering=1) as f:
                def write(row):
                    line = json.dumps(row, allow_nan=False, separators=(",", ":")) + "\n"
                    if f.tell() + len(line.encode("utf8")) + 1 > 20_000_000:
                        raise RuntimeError("diagnostic size limit reached")
                    f.write(line)
                while not self.stop.is_set() or not self.jobs.empty() or not self.transitions.empty():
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
                    started = time.perf_counter()
                    try:
                        obs, detail = self.model.analyze(frame)
                        v = vector(detail["scores"])
                        score = predict(self.classifier, v) if self.classifier is not None and v is not None else None
                        row.update({"scores": detail["scores"], "presentation": detail["presentation"],
                                    "owner_candidate": detail["owner_candidate"], "gauge": obs["gauge"],
                                    "hud_visible": obs["hud_visible"], "local_model_score": score,
                                    "local_model_candidate": score >= THRESHOLD if score is not None else None,
                                    "reason": detail.get("reason")})
                    except Exception as exc:
                        self.errors += 1
                        row["error_type"] = type(exc).__name__
                    row["temporal_candidate"] = self.timeline.step(row)
                    self.candidate_match = row["match"] if self.timeline.started is not None else None
                    row["duration_ms"] = round((time.perf_counter() - started)*1000, 3)
                    row["dropped"] = self.dropped
                    write(row)
                    self.rows += 1
        except Exception as exc:
            self.failure = type(exc).__name__
            print("AWAKENING V3 RECORDING STOPPED:", self.failure, file=sys.stderr, flush=True)

    def close(self):
        self.stop.set()
        self.thread.join(5)
        return not self.thread.is_alive()


def launch(frames, model_file):
    import main
    from bgm_research_v2.model import ResearchModel
    if not hasattr(main, "VisualBridge"):
        raise RuntimeError("installed devkit bridge is required")
    classifier = None
    if model_file is not None:
        classifier = json.loads(Path(model_file).read_text(encoding="utf8"))["model"]
        predict(classifier, np.zeros(len(FEATURES)))
    research = ResearchModel(frames)
    root = Path(__file__).resolve().parent
    out = root / "diagnostics"
    out.mkdir(exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    log = out / f"awakening-v3-{stamp}.jsonl"
    status = out / f"awakening-v3-{stamp}.json"
    with log.open("x", encoding="utf8") as f:
        f.write(json.dumps({"type": "session_start", "mode": "shadow", "model": classifier is not None}) + "\n")
        f.flush()
    shadow = Shadow(research, classifier, log)
    previous = main.VisualBridge
    class Factory:
        @staticmethod
        def from_env():
            return shadow
    main.VisualBridge = Factory
    print("AWAKENING V3 DIAGNOSTICS READY:", log, flush=True)
    try:
        from gui import launch as gui_launch
        gui_launch(debug=True)
    finally:
        main.VisualBridge = previous
        joined = shadow.close()
        data = {"rows": shadow.rows, "dropped": shadow.dropped, "errors": shadow.errors,
                "worker_failure": shadow.failure, "worker_joined": joined,
                "transition_drops": shadow.transition_drops,
                "model_enabled": classifier is not None, "mode": "shadow"}
        status.write_text(json.dumps(data, indent=2), encoding="utf8")
        if joined:
            archive = out / f"awakening-v3-session-{stamp}.zip"
            with zipfile.ZipFile(archive, "x", zipfile.ZIP_DEFLATED) as z:
                z.write(log, log.name)
                z.write(status, status.name)
            print("AWAKENING V3 SESSION:", archive, data, flush=True)
        else:
            print("Worker did not terminate; raw logs retained.", file=sys.stderr, flush=True)
    return 0 if joined and shadow.rows and not shadow.failure and not shadow.errors and not shadow.transition_drops else 2


def main_cli():
    p = argparse.ArgumentParser(description=__doc__)
    research = Path.home() / "Documents/Codex/2026-12-02/project-starward-custom-bgm-unofficial-working"
    p.add_argument("--frames", type=Path, default=research / "work/unified-diagnostic-session-20261202-03/capture/frames")
    p.add_argument("--labels", type=Path, default=research / "outputs/starward-session-analysis/manual-visual-labels.jsonl")
    p.add_argument("--model", type=Path)
    p.add_argument("--train", action="store_true")
    a = p.parse_args()
    if a.train:
        output = a.model or Path(__file__).resolve().parent / "diagnostics/awakening-v3-candidate.json"
        train(a.frames, a.labels, output)
        return 0
    return launch(a.frames, a.model)


if __name__ == "__main__":
    raise SystemExit(main_cli())
