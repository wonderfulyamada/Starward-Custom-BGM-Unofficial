"""Synthetic tests for awakening v3; no game captures or Windows needed."""
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace as NS
import unittest
import numpy as np
from run_awakening_v3 import FEATURES, fit, predict, vector, label, metrics, Sampler, TemporalEvidence, Shadow

def state():
    return NS(state="BATTLE", BATTLE="BATTLE", READY="READY", AWAKENING="AWAKENING",
              IDLE="IDLE", RESULT="RESULT",
              input_assist=NS(enabled=True, active=False, recent=False, last_combo_activation=None))

def sample(t, **kw):
    return dict(t=t, match=1, episode=1, armed=True, presentation="awakening",
                owner_candidate="local", scores={"diagonal_text": .9}, **kw)

class ClassifierTests(unittest.TestCase):
    def test_separates_synthetic_examples(self):
        x = np.array([[.1]*7, [.2]*7, [.8]*7, [.9]*7])
        model = fit(x, [0,0,1,1])
        self.assertLess(predict(model, x[0]), .3)
        self.assertGreater(predict(model, x[-1]), .7)
    def test_json_roundtrip_and_invalid(self):
        model = json.loads(json.dumps(fit([[0]*7,[1]*7],[0,1])))
        self.assertGreater(predict(model, np.ones(7)), .7)
        model["scale"][0] = 0
        with self.assertRaises(ValueError):
            predict(model, np.zeros(7))
    def test_unknown_is_not_negative(self):
        self.assertIsNone(label({"cutin_visible":"unknown"}))
        self.assertIsNone(label({"cutin_visible":"positive","cutin_owner":None}))
        self.assertEqual(label({"cutin_visible":"positive","cutin_owner":"enemy"}),0)
        self.assertEqual(label({"cutin_visible":"positive","cutin_owner":"local"}),1)
        self.assertEqual(label({"cutin_visible":"negative"}),0)
    def test_incomplete_features_and_classes(self):
        self.assertIsNone(vector({}))
        self.assertIsNone(vector(dict.fromkeys(FEATURES, float("nan"))))
        with self.assertRaises(ValueError):
            fit([[0]*7], [0])
        self.assertEqual(metrics([0,0,1,1],[0,1,0,1]),dict(tp=1,tn=1,fp=1,fn=1))

class SamplerTests(unittest.TestCase):
    def test_input_burst_and_repress(self):
        s, st = Sampler(), state()
        self.assertFalse(s.select(0,st)["armed"])
        self.assertIsNone(s.select(.1,st))
        st.input_assist.recent = True
        st.input_assist.last_combo_activation = .1
        self.assertTrue(s.select(.1,st)["armed"])
        self.assertIsNone(s.select(.11,st))
        self.assertTrue(s.select(.15,st)["armed"])
        st.input_assist.last_combo_activation = .2
        self.assertEqual(s.select(.2,st)["episode"],2)
        self.assertFalse(s.select(2.3,st)["armed"])
        st.state = st.RESULT
        self.assertIsNone(s.select(2.4,st))
        st.state = st.BATTLE
        st.input_assist.recent = False
        self.assertEqual(s.select(2.5,st)["match"],2)
    def test_disabled_input_and_candidate_tracking(self):
        s, st = Sampler(), state()
        st.input_assist.enabled = False
        st.input_assist.active = True
        self.assertFalse(s.select(0,st)["armed"])
        self.assertIsNone(s.select(.1,st,1))
        self.assertIsNotNone(s.select(.2,st,1))

class TemporalTests(unittest.TestCase):
    def test_no_start_without_input_or_foreign(self):
        e = TemporalEvidence()
        for t in (0,.1,.2):
            self.assertIsNone(e.step({**sample(t),"armed":False}))
        for t in (.3,.4,.5):
            self.assertIsNone(e.step({**sample(t),"owner_candidate":"enemy","local_model_score":.99}))
    def test_reject_duplicate_and_gap_then_start(self):
        e = TemporalEvidence()
        self.assertIsNone(e.step(sample(0)))
        self.assertIsNone(e.step(sample(0)))
        self.assertIsNone(e.step(sample(.1)))
        self.assertIsNone(e.step(sample(.7)))
        self.assertEqual(e.step(sample(.8)),"START_CANDIDATE")
        self.assertIsNone(e.step(sample(.9)))
    def test_end_needs_visible_nonzero_then_three_zeros(self):
        e = TemporalEvidence()
        e.step(sample(0)); e.step(sample(.1))
        def gauge(t,g,**kw):
            return {**sample(t),"presentation":"unknown","owner_candidate":None,
                    "hud_visible":True,"legacy_hud":True,"gauge":g,"legacy_glow":"ABSENT",**kw}
        for t in (2,2.2,2.4):
            self.assertIsNone(e.step(gauge(t,0)))
        e.step(gauge(2.6,10))
        e.step(gauge(2.8,0))
        e.step(gauge(3.0,0,hud_visible=False))
        self.assertIsNone(e.step(gauge(3.2,0)))
        self.assertIsNone(e.step(gauge(3.4,0)))
        self.assertEqual(e.step(gauge(3.6,0)),"END_CANDIDATE")
        self.assertIsNone(e.step(sample(3.7)))
    def test_model_can_disagree_and_match_reset(self):
        e = TemporalEvidence()
        self.assertIsNone(e.step(sample(0,local_model_score=.1)))
        self.assertIsNone(e.step(sample(.1,local_model_score=.1)))
        e.step(sample(.2))
        self.assertEqual(e.step(sample(.3)),"START_CANDIDATE")
        self.assertIsNone(e.step({**sample(.4),"match":2}))
        self.assertEqual(e.step({**sample(.5),"match":2}),"START_CANDIDATE")

class WorkerTests(unittest.TestCase):
    def test_worker_records_without_changing_state_or_playback(self):
        class Fake:
            def analyze(self, frame):
                return {"gauge":None,"hud_visible":False}, {"scores":dict.fromkeys(FEATURES,.1),
                    "presentation":"unknown","owner_candidate":None}
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/"rows.jsonl"
            sh = Shadow(Fake(),None,path)
            try:
                st=state()
                self.assertIsNone(sh.step(None,0,st,None,NS()))
                self.assertEqual(st.state,"BATTLE")
            finally:
                self.assertTrue(sh.close())
            rows=[json.loads(x) for x in path.read_text().splitlines()]
            self.assertEqual(len(rows),1)
            self.assertEqual(rows[0]["match"],1)
            self.assertIsNone(rows[0]["local_model_score"])
            self.assertIsNone(rows[0]["temporal_candidate"])
            self.assertEqual(sh.errors,0)

class IntegrationTests(unittest.TestCase):
    def test_training_excludes_validation_reference_group_and_unknown(self):
        import sys
        from unittest.mock import patch
        from run_awakening_v3 import train
        calls = []
        class FakeModel:
            def __init__(self, frames, exclude_group=None):
                calls.append(exclude_group)
                self.geometry = NS(classify=self.classify)
            def classify(self, frame):
                local = int(frame[0,0,0]) == 200
                return ("awakening" if local else "unknown", "local" if local else None,
                        dict.fromkeys(FEATURES, .9 if local else .1))
        def frame(path):
            n = int(path.stem[6:])
            a = np.zeros((64,64,3),dtype=np.uint8)
            a[:32,:32] = 200 if n % 2 else 40
            return a
        groups = {"a": (), "b": (), "c": ()}
        mod = NS(ResearchModel=FakeModel, REFERENCE_GROUPS=groups, normalize_frame=lambda x:x)
        reader = NS(load_frame=frame)
        with tempfile.TemporaryDirectory() as d, patch.dict(sys.modules, {
                "bgm_research_v2.model":mod, "bgm_research_v2.gauge_reader":reader}):
            root = Path(d)
            rows = []
            for n,g in enumerate(groups):
                for j in (1,2):
                    rows.append(dict(evaluation_group=g,frame_id=f"frame-{n*2+j:08}.png",
                                     cutin_visible="positive" if j==1 else "negative",
                                     cutin_owner="local" if j==1 else None))
            rows.append(dict(evaluation_group="a",frame_id="frame-00000099.png",cutin_visible="unknown"))
            labels=root/"labels.jsonl"
            labels.write_text("\n".join(map(json.dumps,rows)),encoding="utf8")
            destination=root/"model.json"
            train(root,labels,destination)
            data=json.loads(destination.read_text())
            self.assertEqual(calls,["a","b","c",None])
            self.assertEqual(data["report"]["usable"],6)
            self.assertEqual(len(data["report"]["folds"]),3)
            self.assertTrue(all(f["candidate"]=={"tp":1,"tn":1,"fp":0,"fn":0} for f in data["report"]["folds"]))
            with self.assertRaises(FileExistsError):
                train(root,labels,destination)

    def test_launcher_preserves_legacy_bridge_and_archives_transitions(self):
        import sys
        import zipfile
        from unittest.mock import patch
        import run_awakening_v3 as v3
        class FakeModel:
            def __init__(self, frames):
                pass
            def analyze(self, frame):
                return {"gauge":0,"hud_visible":True}, {"scores":dict.fromkeys(FEATURES,.1),
                    "presentation":"unknown","owner_candidate":None}
        prior = object()
        app = NS(VisualBridge=prior)
        def gui_launch(debug):
            bridge = app.VisualBridge.from_env()
            st = state()
            self.assertIsNone(bridge.step(None,1,st,None,NS()))
            bridge.after_update(1,st,"READY",None,NS())
        with tempfile.TemporaryDirectory() as d, patch.dict(sys.modules,{
                "main":app,"gui":NS(launch=gui_launch),
                "bgm_research_v2.model":NS(ResearchModel=FakeModel)}), patch.object(v3,"__file__",str(Path(d)/"run.py")):
            self.assertEqual(v3.launch(Path(d),None),0)
            self.assertIs(app.VisualBridge,prior)
            archives=list((Path(d)/"diagnostics").glob("*.zip"))
            self.assertEqual(len(archives),1)
            with zipfile.ZipFile(archives[0]) as z:
                rows=[json.loads(line) for line in z.read(next(n for n in z.namelist() if n.endswith(".jsonl"))).splitlines()]
            self.assertTrue(any(row.get("type")=="legacy_transition" for row in rows))
            self.assertTrue(any(row.get("match")==1 for row in rows))


if __name__ == "__main__":
    unittest.main()
