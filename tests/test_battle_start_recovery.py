"""Synthetic tests for the GO-miss recovery hook."""
import unittest
from types import SimpleNamespace as NS
from battle_start_recovery import StartEvidence, hud_evidence, install


def normal(**kw):
    return NS(**(dict(classification="normal", hud_observable=True, gauge_level=.5,
                      cut_in_detected=False) | kw))


class FakeState:
    IDLE, BATTLE, READY, AWAKENING, RESULT = "IDLE", "BATTLE", "READY", "AWAKENING", "RESULT"

    def __init__(self):
        self.state = self.IDLE
        self.events = []
        self.transitions = []
        self._bgm_visual_bridge = NS(after_update=lambda t,s,p,*a:self.transitions.append((p,s.state)))

    def handle_log_event(self,t,event):
        self.events.append(event)
        if event == "BATTLE_START":
            self.state = self.BATTLE
        elif event == "LOBBY":
            self.state = self.IDLE


class Detector:
    def __init__(self):
        self.burst_geometry = None
        self.probes = 0
        self.resets = 0
        self.burst = normal()

    def reset_burst_calibration(self):
        self.resets += 1
        self.burst_geometry = None

    def burst_metrics(self,frame,calibrate,mode):
        self.probes += 1
        self.burst_geometry = object()
        return self.burst


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        def frame(image,t,cfg,detector,state,debug):
            if image == "GO" and state.state == state.IDLE:
                state.state = state.BATTLE
                state.events.append("GO_START")
        self.main = NS(process_frame=frame)
        self.original_frame = frame
        self.original_event = FakeState.handle_log_event
        self.restore = install(self.main,FakeState)
        self.addCleanup(self.restore)
        self.state, self.detector = FakeState(), Detector()

    def frames(self,times,image=None):
        for t in times:
            self.main.process_frame(image,t,{},self.detector,self.state,False)

    def test_hint_alone_and_hud_alone_do_not_start(self):
        self.frames(range(10))
        self.assertEqual(self.detector.probes,0)
        self.state.handle_log_event(10,"BATTLE_HINT")
        self.detector.burst = normal(hud_observable=False)
        self.frames(range(11,20))
        self.assertEqual(self.state.state,"IDLE")

    def test_recover_once_and_restore(self):
        self.state.handle_log_event(0,"BATTLE_HINT")
        self.frames([24+i*.2 for i in range(12)])
        self.assertEqual(self.state.events.count("BATTLE_START"),1)
        self.assertEqual(self.state.transitions,[("IDLE","BATTLE")])
        self.assertEqual(self.detector.resets,1)
        self.restore()
        self.assertIs(self.main.process_frame,self.original_frame)
        self.assertIs(FakeState.handle_log_event,self.original_event)

    def test_go_has_priority(self):
        self.state.handle_log_event(0,"BATTLE_HINT")
        self.frames([1,1.2,1.4])
        self.frames([1.6],"GO")
        self.frames([2,3])
        self.assertEqual(self.state.events,["BATTLE_HINT","GO_START"])

    def test_lobby_end_and_expired_hint_cancel(self):
        for event in ("LOBBY","BATTLE_END","MATCH_MATCHING"):
            self.state.handle_log_event(0,"BATTLE_HINT")
            self.frames([1,1.2])
            self.state.handle_log_event(1.3,event)
            self.frames([2+i*.2 for i in range(10)])
            self.assertEqual(self.state.state,"IDLE")
        self.state.handle_log_event(10,"BATTLE_HINT")
        self.state.handle_log_event(90,"BATTLE_HINT")
        self.frames([101+i*.2 for i in range(10)])
        self.assertEqual(self.state.state,"IDLE")

    def test_missing_or_gapped_hud_restarts_streak(self):
        e=StartEvidence()
        e.event(0,"BATTLE_HINT",True)
        for t in (1,1.2,1.4,1.6):
            self.assertFalse(e.observe(t,True))
        self.assertFalse(e.observe(1.8,False))
        self.assertFalse(e.observe(2,True))
        self.assertFalse(e.observe(3,True))
        for t in (3.2,3.4,3.6,3.8):
            self.assertFalse(e.observe(t,True))
        self.assertTrue(e.observe(4,True))

    def test_invalid_hud_never_confirms(self):
        for b in (normal(gauge_level=None),normal(gauge_level=float("nan")),
                  normal(gauge_level=True),normal(gauge_level=1.1),
                  normal(cut_in_detected=True),normal(classification="unknown")):
            self.assertFalse(hud_evidence(b,object()))
        self.assertFalse(hud_evidence(normal(),None))
        self.assertTrue(hud_evidence(normal(),object()))

    def test_recalibration_recovers_after_invalid_hud(self):
        self.state.handle_log_event(0,"BATTLE_HINT")
        self.detector.burst=normal(hud_observable=False)
        self.frames([1+i*.2 for i in range(46)])
        self.assertGreaterEqual(self.detector.resets,2)
        self.assertEqual(self.state.state,"IDLE")
        self.detector.burst=normal()
        self.frames([11+i*.2 for i in range(10)])
        self.assertEqual(self.state.state,"BATTLE")

    def test_probe_failure_preserves_legacy_go(self):
        self.state.handle_log_event(0,"BATTLE_HINT")
        def fail(*a,**k):
            raise ValueError("probe")
        self.detector.burst_metrics=fail
        self.frames([1])
        self.assertTrue(self.state._start_recovery_failed)
        self.frames([2],"GO")
        self.assertEqual(self.state.state,"BATTLE")


if __name__ == "__main__":
    unittest.main()
