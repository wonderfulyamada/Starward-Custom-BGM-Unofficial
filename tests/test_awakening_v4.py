"""Adversarial tests for audited awakening v4. Synthetic, no real game."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from types import SimpleNamespace as NS
from unittest.mock import patch
import zipfile

import numpy as np
from awakening_v4_core import InputLatch, Sampler, Timeline, attach_monitor
from evaluate_awakening_v4 import evaluate
from run_awakening_v3 import FEATURES, fit
import run_awakening_v4 as v4


def state():
    return NS(state="BATTLE", BATTLE="BATTLE", READY="READY", AWAKENING="AWAKENING",
              IDLE="IDLE", RESULT="RESULT", input_assist=NS(buttons=(1,2), enabled=True, cfg={}))


def local(t, **kw):
    return dict(t=t, match=1, episode=1, armed=True, presentation="awakening",
                owner_candidate="local", model_status="scored", local_model_score=.95) | kw


def hud(t, **kw):
    return local(t, presentation="unknown", owner_candidate=None, hud_visible=True,
                 legacy_hud=True, gauge=0, legacy_glow="ABSENT") | kw


class InputTests(unittest.TestCase):
    def setUp(self):
        self.latch = InputLatch()
        self.latch.configure((1,2),match=1)
        self.latch.feed(0,{10:set(),20:set()},[])

    def test_short_combo_survives_empty_final_snapshot(self):
        self.latch.feed(.01,{10:set(),20:set()},[(10,1,True),(10,2,True),(10,1,False),(10,2,False)])
        self.assertEqual(self.latch.latest(.02),(1,.01))
        self.assertIsNone(self.latch.latest(.005))
        self.assertEqual(self.latch.drain(),[dict(type="input_edge",match=1,episode=1,t=.01)])
        self.assertEqual(self.latch.drain(),[])

    def test_cross_controller_combination_never_arms(self):
        self.latch.feed(.01,{10:{1},20:{2}},[(10,1,True),(20,2,True)])
        self.assertIsNone(self.latch.latest(.02))

    def test_reconnect_held_and_repeat(self):
        self.latch.feed(.01,{10:{1,2},20:set()},[])
        self.assertEqual(self.latch.seq,1)
        self.latch.feed(.02,{20:set()},[])
        self.latch.configure((1,2),reset=True,match=2)
        self.latch.feed(.03,{10:{1,2}},[(10,1,True),(10,2,True)])
        self.latch.feed(.04,{10:{1,2}},[])
        self.assertIsNone(self.latch.latest(.05))
        self.latch.feed(.05,{10:set()},[])
        self.latch.feed(.06,{10:{1,2}},[])
        self.latch.feed(.07,{10:{1,2}},[])
        self.assertEqual(self.latch.latest(.07),(2,.06))

    def test_grace_and_monitor_gap(self):
        self.latch.feed(.01,{10:{1}},[])
        self.latch.feed(.20,{10:{1}},[])
        self.latch.feed(.28,{10:{1,2}},[])
        self.assertEqual(self.latch.seq,0)
        self.latch.feed(.29,{10:set()},[])
        self.latch.feed(.30,{10:{1,2}},[])
        self.assertEqual(self.latch.seq,1)
        self.latch.feed(.65,{10:{1,2}},[])
        self.assertIsNone(self.latch.latest(.66))

    def test_sampler_match_boundary_and_future_edge(self):
        s,st=Sampler(self.latch),state()
        self.assertFalse(s.select(0,st)["armed"])
        self.latch.feed(.01,{10:set()},[])
        self.latch.feed(.02,{10:set()},[(10,1,True),(10,2,True),(10,2,False),(10,1,False)])
        self.assertIsNone(s.select(.015,st))
        self.assertTrue(s.select(.03,st)["armed"])
        st.state=st.RESULT
        s.boundary(st)
        st.state=st.BATTLE
        s.boundary(st)
        self.latch.feed(.04,{10:{1,2}},[])
        self.assertFalse(s.select(.05,st)["armed"])
        self.assertEqual(s.match,2)

    def test_monitor_hook_preserves_original_and_event_order(self):
        class Monitor:
            def _publish(self,p,j,e):
                self.called=True
            def read(self):
                return frozenset(),{}
        original=Monitor._publish
        p=NS(JOYBUTTONDOWN=1,JOYBUTTONUP=2)
        j=[NS(get_instance_id=lambda:10)]
        clock=iter([.01,.02])
        restore=attach_monitor(self.latch,Monitor,lambda:next(clock))
        try:
            m=Monitor()
            m._publish(p,j,[])
            m._publish(p,j,[NS(type=typ,instance_id=10,button=b)
                            for typ,b in ((1,1),(1,2),(2,1),(2,2))])
            self.assertTrue(m.called)
            self.assertEqual(self.latch.latest(.03),(1,.02))
        finally:
            restore()
        self.assertIs(Monitor._publish,original)


class TimelineTests(unittest.TestCase):
    def test_unknown_and_missing_model_cannot_start(self):
        a=Timeline("model")
        for t in (0,.1,.2):
            self.assertEqual(a.step(local(t,presentation="unknown",owner_candidate=None)),[])
        for t in (.3,.4,.5):
            self.assertEqual(a.step(local(t,model_status="unavailable")),[])
        for t in (.6,.7):
            self.assertEqual(a.step(local(t,owner_candidate="enemy")),[])
        self.assertEqual(a.step(local(.8)),[])
        self.assertEqual(a.step(local(1.2)),["START"])

    def test_sparse_local_and_duplicate(self):
        a=Timeline("rules")
        self.assertEqual(a.step(local(0)),[])
        self.assertEqual(a.step(local(0)),[])
        self.assertEqual(a.step(local(.4)),["START"])
        self.assertEqual(a.step(local(.5)),[])

    def test_no_start_without_input_and_foreign(self):
        a=Timeline("rules")
        for t in (0,.1):
            self.assertEqual(a.step(local(t,armed=False)),[])
        for t in (.2,.3):
            self.assertEqual(a.step(local(t,owner_candidate="partner")),[])

    def test_glow_evidence_recovers_positive_ocr_miss(self):
        a=Timeline("rules")
        a.step(local(0)); a.step(local(.1))
        a.step(hud(.8,gauge=None,legacy_glow="PRESENT"))
        a.step(hud(1.6)); a.step(hud(1.8))
        self.assertEqual(a.step(hud(2.0)),["END"])
        self.assertEqual(a.step(hud(2.2)),[])

    def test_uncertain_end_is_lost_not_end_and_new_episode_works(self):
        a=Timeline("rules")
        a.step(local(0)); a.step(local(.1))
        for t in (1.7,1.9,2.1,2.5):
            self.assertEqual(a.step(hud(t)),[])
        self.assertEqual(a.step(hud(3.2)),["TRACKING_LOST"])
        a.step(local(3.3,episode=2))
        self.assertEqual(a.step(local(3.5,episode=2)),["START"])

    def test_second_local_episode_recovers_stuck_track(self):
        a=Timeline("rules")
        a.step(local(0)); a.step(local(.1))
        a.step(local(.2,episode=2))
        self.assertEqual(a.step(local(.4,episode=2)),[])
        a.step(hud(.7,gauge=5,legacy_glow="PRESENT"))
        a.step(local(1.0,episode=2))
        self.assertEqual(a.step(local(1.4,episode=2)),["TRACKING_LOST","START"])
        self.assertEqual(a.step(local(1.5,match=2,episode=3)),[])
        self.assertEqual(a.step(local(1.9,match=2,episode=3)),["START"])

    def test_unobservable_frame_and_gap_break_end_streak(self):
        a=Timeline("rules")
        a.step(local(0)); a.step(local(.1))
        a.step(hud(1.2,gauge=5))
        a.step(hud(1.6)); a.step(hud(1.8))
        a.step(hud(2.0,hud_visible=False))
        a.step(hud(2.2)); a.step(hud(2.4))
        self.assertEqual(a.step(hud(2.6)),["END"])


class WorkerTests(unittest.TestCase):
    def test_fail_open_on_configuration_error(self):
        with tempfile.TemporaryDirectory() as d:
            sh=v4.Shadow(None,None,Path(d)/"rows.jsonl")
            st=state(); st.input_assist.cfg["gamepad_awakening_grace_ms"]="invalid"
            try:
                self.assertIsNone(sh.step(None,0,st,None,NS()))
                self.assertEqual(st.state,"BATTLE")
                self.assertEqual(sh.hook_failure,"ValueError")
            finally:
                self.assertTrue(sh.close())

    def test_model_fault_does_not_poison_rule_timeline(self):
        class Fake:
            def analyze(self,frame):
                return {"gauge":None,"hud_visible":False},{"scores":dict.fromkeys(FEATURES,.9),
                    "presentation":"awakening","owner_candidate":"local"}
        with tempfile.TemporaryDirectory() as d:
            sh=v4.Shadow(Fake(),{},Path(d)/"rows.jsonl")
            try:
                with patch.object(v4,"predict",side_effect=ValueError("model fault")):
                    rows=[local(0),local(.1)]
                    for row in rows:
                        sh.analyze(None,row)
                self.assertEqual(rows[1]["events"]["rules"],["START"])
                self.assertEqual(rows[1]["events"]["model"],[])
                self.assertEqual(rows[1]["model_status"],"error")
                self.assertNotIn("error_type",rows[1])
            finally:
                self.assertTrue(sh.close())

    def test_launcher_records_edges_and_keeps_review_separate(self):
        class FakeModel:
            def __init__(self,frames):
                pass
            def analyze(self,frame):
                return {"gauge":None,"hud_visible":False},{"scores":dict.fromkeys(FEATURES,.1),
                    "presentation":"unknown","owner_candidate":None}
        class Monitor:
            def _publish(self,*args):
                pass
        original=Monitor._publish
        prior=object()
        app=NS(VisualBridge=prior)
        def gui_launch(debug):
            sh=app.VisualBridge.from_env()
            st=state()
            sh.sampler.boundary(st)
            sh.latch.feed(0,{10:set()},[])
            sh.latch.feed(.01,{10:set()},[(10,1,True),(10,2,True),(10,1,False),(10,2,False)])
            self.assertIsNone(sh.step(np.zeros((64,64,3),np.uint8),.02,st,None,NS()))
            sh.after_update(.02,st,"READY",None,NS())
        with tempfile.TemporaryDirectory() as d, patch.dict(sys.modules,{
                "main":app,"gui":NS(launch=gui_launch),"gamepad_input":NS(_GamepadMonitor=Monitor),
                "bgm_research_v2.model":NS(ResearchModel=FakeModel)}), patch.object(v4,"__file__",str(Path(d)/"run.py")):
            self.assertEqual(v4.launch(Path(d),review_frames=True),0)
            self.assertIs(app.VisualBridge,prior)
            self.assertIs(Monitor._publish,original)
            out=Path(d)/"diagnostics"
            with zipfile.ZipFile(next(out.glob("*-session-*.zip"))) as z:
                self.assertTrue(all(n.endswith((".json",".jsonl")) for n in z.namelist()))
                rows=[json.loads(line) for line in z.read(next(n for n in z.namelist() if n.endswith(".jsonl"))).splitlines()]
            self.assertTrue(any(r.get("type")=="input_edge" for r in rows))
            self.assertTrue(any(r.get("armed") for r in rows))
            self.assertTrue(any(r.get("type")=="legacy_transition" for r in rows))
            with zipfile.ZipFile(next(out.glob("*LOCAL-REVIEW*.zip"))) as z:
                self.assertEqual(len(z.namelist()),1)
                self.assertTrue(z.namelist()[0].endswith(".jpg"))


class EvaluationTests(unittest.TestCase):
    def test_event_coverage_and_input_miss(self):
        rows=[dict(type="session_start",session="a",model=False),
              dict(type="input_edge",match=1,episode=1,t=1.0),
              dict(type="input_edge",match=1,episode=2,t=2.0),
              dict(type="legacy_transition",match=1,t=1.2,before="READY",after="AWAKENING"),
              dict(match=1,t=1.3,armed=True,episode=1,events={"rules":["START"]},duration_ms=20),
              dict(match=1,t=2.4,events={"rules":["START"]}),
              dict(match=1,t=4.0,events={"rules":["TRACKING_LOST"]}),
              dict(match=1,t=10.0,events={"rules":["START"]})]
        truth=dict(source="manual_video_review",session="a",coverage=[{"match":1,"from":0,"to":5}],
                   events=[dict(match=1,kind="START",t=1),dict(match=1,kind="END",t=3)])
        r=evaluate(rows,truth)
        self.assertEqual(r["input_edges_without_armed_sample"],1)
        self.assertEqual(r["results"]["rules"]["START"]["tp"],1)
        self.assertEqual(r["results"]["rules"]["START"]["fp"],1)
        self.assertEqual(r["results"]["rules"]["END"]["fn"],1)
        self.assertEqual(r["results"]["rules"]["tracking_lost"],1)
        self.assertEqual(r["results"]["rules"]["unreviewed_predictions"],1)
        self.assertEqual(r["results"]["model"]["status"],"not_enabled")
        with self.assertRaises(ValueError):
            evaluate(rows,truth|{"session":"other"})


if __name__=="__main__":
    unittest.main()
