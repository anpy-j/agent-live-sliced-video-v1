import copy
import json
import os
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_video import breath, rule_pipeline
from agent_video.pipeline import run as pipeline
from agent_video.server import Application


class BreathTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(); self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.settings = self.root / 'rules.json'
        env = patch.dict(os.environ, {'LIVECUT_RULE_PIPELINE': str(self.settings)})
        env.start(); self.addCleanup(env.stop)
        self.clips = [{'id': 1, 'text': '版型很好', 'start': 0., 'end': 3.}]
        self.words = [{'s': .5, 'e': 2.5}]

    def test_default_off_strict_bypass(self):
        self.assertFalse(rule_pipeline.load_settings()['features']['breath']['enabled'])
        original = copy.deepcopy(self.clips)
        with patch.object(breath, 'calibrate', side_effect=AssertionError('must not run')):
            self.assertIsNone(pipeline._calibrate_breath(self.clips, 'missing.mp4'))
        self.assertEqual(original, self.clips)
        rule_pipeline.save_setting(self.settings, 'breath', {'enabled': True})
        with patch.object(breath, 'calibrate', return_value={'ok': True}) as call:
            self.assertEqual(pipeline._calibrate_breath(self.clips, 'missing.mp4'), {'ok': True})
            call.assert_called_once()
        rule_pipeline.save_setting(self.settings, 'breath', {'enabled': False})
        with patch.object(breath, 'calibrate', side_effect=AssertionError('must not run')):
            self.assertIsNone(pipeline._calibrate_breath(self.clips, 'missing.mp4'))

    def test_speech_guard_snapshot_and_no_expansion(self):
        original = copy.deepcopy(self.clips)
        with patch.object(breath, 'pauses', return_value=[(0., .55), (2.45, 3.)]):
            result = breath.calibrate(self.clips, 'source', words=self.words)
        self.assertEqual(self.clips, original)
        self.assertEqual(result['cleaned_candidates'][0]['start'], .47)
        self.assertEqual(result['cleaned_candidates'][0]['end'], 2.53)
        self.assertEqual(breath.restore(result, self.clips), result['cleaned_candidates'])
        result['cleaned_candidates'][0]['start'] = -.1
        with self.assertRaises(ValueError):
            breath.restore(result, self.clips)
        self.assertIs(breath.restore(None, self.clips), self.clips)

    def test_asr_edge_correction_is_bounded_and_does_not_delete_a_token(self):
        words = [{'s':0., 'e':.3}, {'s':2.7, 'e':3.}]
        with patch.object(breath, 'pauses', return_value=[(0., .7), (2.3, 3.)]):
            result = breath.calibrate(self.clips, 'source', words=words)
        self.assertEqual(result['cleaned_candidates'][0]['start'], .12)
        self.assertEqual(result['cleaned_candidates'][0]['end'], 2.88)

    def test_virtual_source_and_speed_mapping(self):
        from agent_video.timeline import VirtualTimeline, TimelineSegment
        virtual = VirtualTimeline('test', segments=[TimelineSegment('s',0,3,'source.mp4',100,106,2)])
        def detect(media, start, end):
            self.assertEqual(media,'source.mp4')
            return [(100.,101.)] if start == 100 else [(105.,106.)]
        with patch.object(breath,'pauses',side_effect=detect):
            result = breath.calibrate(self.clips,'unused',virtual,words=self.words)
        self.assertEqual(result['cleaned_candidates'][0]['start'],.42)
        self.assertEqual(result['cleaned_candidates'][0]['end'],2.58)

    def test_s4_on_snapshot_render_reuse_and_off_removes_snapshot(self):
        from agent_video.filler_rules import clips_digest
        work = self.root / 'work'; work.mkdir()
        (work/'timeline.json').write_text(json.dumps({'clauses':[
            {**self.clips[0], 'usable': True, 'unit': 0}], 'duration':3}))
        (work/'clauses.json').write_text(json.dumps({'words':self.words}))
        response = {'main_product':'外套', 'sections':[{'role':'hook','ids':[1]}], 'ordered_ids':[1]}
        # Keep this test independent from the user's actual filler rule configuration.
        with patch.dict(os.environ, {'LIVECUT_FILLER_RULES':str(self.root/'filler.json')}), \
                patch.object(pipeline,'ai_call',return_value=response), \
                patch.object(pipeline,'render_video'):
            rule_pipeline.save_setting(self.settings,'breath',{'enabled':False})
            baseline = pipeline.run_pipeline_stage('source', str(work), 'order', target_seconds=(2,4))
            self.assertNotIn('breath_detection',baseline)
            with patch.object(breath,'pauses',return_value=[(0.,.5),(2.5,3.)]) as detector:
                rule_pipeline.save_setting(self.settings,'breath',{'enabled':True})
                enabled = pipeline.run_pipeline_stage('source', str(work), 'order', target_seconds=(2,4))
                self.assertTrue(detector.called)
            self.assertEqual(baseline['filler_cleanup'],enabled['filler_cleanup'])
            self.assertEqual(enabled['breath_detection']['cleaned_digest'],
                             clips_digest(enabled['breath_detection']['cleaned_candidates']))
            rule_pipeline.save_setting(self.settings,'breath',{'enabled':False})
            with patch.object(breath,'calibrate',side_effect=AssertionError('render must reuse saved cuts')):
                rendered = pipeline.run_pipeline_stage('source',str(work),'render',target_seconds=(2,4))
            self.assertAlmostEqual(rendered['segments'][0]['start'],.42)
            self.assertAlmostEqual(rendered['segments'][0]['end'],2.58)
            disabled = pipeline.run_pipeline_stage('source',str(work),'order',target_seconds=(2,4))
            self.assertEqual(disabled,baseline)

    def test_no_words_no_pause_and_all_silence_preserve_cuts(self):
        with patch.object(breath, 'pauses', side_effect=AssertionError('no words')):
            self.assertEqual(breath.calibrate(self.clips, 'source')['cleaned_candidates'], self.clips)
        for found in ([], [(0., 1.), (2., 3.)]):
            with patch.object(breath, 'pauses', return_value=found):
                self.assertEqual(breath.calibrate(self.clips, 'source', words=self.words)['cleaned_candidates'], self.clips)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg required')
    def test_real_audio_and_isolated_full_trial(self):
        media = self.root / 'source.mp4'
        subprocess.run(['ffmpeg','-v','error','-y','-f','lavfi','-i','color=c=blue:s=160x240:r=25:d=3',
                        '-f','lavfi','-i',"aevalsrc=if(between(t\\,0.5\\,2.5)\\,0.4*sin(2*PI*440*t)\\,0):s=16000:d=3",
                        '-c:v','libx264','-pix_fmt','yuv420p','-c:a','aac','-shortest',str(media)],check=True,
                       capture_output=True)
        result = breath.calibrate(self.clips, str(media), words=self.words)
        self.assertAlmostEqual(result['cleaned_candidates'][0]['start'], .42, delta=.04)
        self.assertAlmostEqual(result['cleaned_candidates'][0]['end'], 2.58, delta=.04)
        app = Application(Path(__file__).resolve().parents[1], self.root / 'app')
        work = self.root / 'job'; work.mkdir()
        (work/'order.json').write_text('{}')
        (work/'clauses.json').write_text(json.dumps({'words': self.words}))
        (work/'manifest.json').write_text(json.dumps({'segments': self.clips*2}))
        job_id = app.store.create_job(title='气口测试',source_path=str(media),workspace=str(work))
        app.store.update_job(job_id,status='completed')
        before = {p.name:p.read_bytes() for p in work.iterdir()}
        trial = app.breath_trials.start({'job_id': job_id})
        deadline = time.monotonic()+90
        while time.monotonic()<deadline:
            state = app.breath_trials.read(trial['id'])
            if state['status'] != 'running': break
            time.sleep(.2)
        self.assertEqual(state['status'], 'completed', state)
        self.assertEqual(len(state['rows']), 2)
        self.assertEqual(state['changed'], 2)
        self.assertEqual(before, {p.name:p.read_bytes() for p in work.iterdir()})
        for name in ('before.mp4','after.mp4','before-0.mp4','after-0.mp4'):
            self.assertTrue(app.breath_trials.media(trial['id'],name).is_file())
        for token, name in [('../x','before.mp4'),(trial['id'],'../manifest.json')]:
            with self.assertRaises(ValueError): app.breath_trials.media(token,name)
        duration = lambda name: float(subprocess.check_output(['ffprobe','-v','error','-show_entries',
            'format=duration','-of','default=nw=1:nk=1',str(app.breath_trials.media(trial['id'],name))]))
        self.assertGreater(duration('before.mp4')-duration('after.mp4'), 1.4)

    def test_estimate_noise_floor_clamping_and_fallback(self):
        # 1) Livestream room floor (-32dB peak) + speech (-14dB peak) -> -29.5dB within [-36, -24]
        samples = ["-32.0"] * 20 + ["-14.0"] * 60
        fake_stdout = "\n".join(f"lavfi.astats.Overall.Peak_level={v}" for v in samples)
        fake_proc = type("P", (), {"returncode": 0, "stdout": fake_stdout, "stderr": ""})()
        with patch("agent_video.breath.subprocess.run", return_value=fake_proc):
            db, meta = breath.estimate_noise_floor_db("live.mp4")
        self.assertFalse(meta["used_fallback"])
        self.assertAlmostEqual(db, -29.5, delta=0.2)
        self.assertGreaterEqual(db, -36.0)
        self.assertLessEqual(db, -24.0)

        # 2) Quiet studio (-inf / -70dB floor) -> clamped at -36.0dB
        quiet_stdout = "\n".join(
            f"lavfi.astats.Overall.Peak_level={v}" for v in (["-inf"] * 20 + ["-12.0"] * 60)
        )
        with patch("agent_video.breath.subprocess.run",
                   return_value=type("P", (), {"returncode": 0, "stdout": quiet_stdout, "stderr": ""})()):
            db_q, meta_q = breath.estimate_noise_floor_db("quiet.mp4")
        self.assertFalse(meta_q["used_fallback"])
        self.assertEqual(db_q, -36.0)

        # 3) Loud room floor (-20dB floor, -8dB speech) -> clamped at -24.0dB
        loud_stdout = "\n".join(
            f"lavfi.astats.Overall.Peak_level={v}" for v in (["-20.0"] * 20 + ["-8.0"] * 60)
        )
        with patch("agent_video.breath.subprocess.run",
                   return_value=type("P", (), {"returncode": 0, "stdout": loud_stdout, "stderr": ""})()):
            db_l, meta_l = breath.estimate_noise_floor_db("loud.mp4")
        self.assertFalse(meta_l["used_fallback"])
        self.assertEqual(db_l, -24.0)

        # 4) ffmpeg error or flat signal -> safe fallback to -38.0dB
        with patch("agent_video.breath.subprocess.run",
                   return_value=type("P", (), {"returncode": 1, "stdout": "", "stderr": "err"})()):
            db_err, meta_err = breath.estimate_noise_floor_db("broken.mp4")
        self.assertTrue(meta_err["used_fallback"])
        self.assertEqual(db_err, -38.0)

        flat_stdout = "\n".join("lavfi.astats.Overall.Peak_level=-22.0" for _ in range(30))
        with patch("agent_video.breath.subprocess.run",
                   return_value=type("P", (), {"returncode": 0, "stdout": flat_stdout, "stderr": ""})()):
            db_flat, meta_flat = breath.estimate_noise_floor_db("flat.mp4")
        self.assertTrue(meta_flat["used_fallback"])
        self.assertEqual(db_flat, -38.0)

    @unittest.skipUnless(shutil.which('ffmpeg'), 'ffmpeg required')
    def test_adaptive_noise_detects_livestream_floor_while_v1_stays_fixed(self):
        # Audio with -31dB background noise during pauses [0..0.5], [1.4..2.2], [3.0..3.5]
        # and -11dB speech during [0.5..1.4] and [2.2..3.0]
        media = self.root / 'noisy_live.mp4'
        expr = (
            "if(between(t\\,0.5\\,1.4)+between(t\\,2.2\\,3.0)\\,"
            "0.4*sin(2*PI*440*t)\\,0.04*sin(2*PI*120*t))"
        )
        subprocess.run([
            'ffmpeg', '-v', 'error', '-y',
            '-f', 'lavfi', '-i', 'color=c=blue:s=160x240:r=25:d=3.5',
            '-f', 'lavfi', '-i', f'aevalsrc={expr}:s=16000:d=3.5',
            '-c:v', 'libx264', '-pix_fmt', 'yuv420p', '-c:a', 'aac', '-shortest', str(media),
        ], check=True, capture_output=True)

        clips = [{'id': 1, 'text': '高腰垂感显瘦', 'start': 0.0, 'end': 3.5}]
        words = [{'s': 0.5, 'e': 1.4}, {'s': 2.2, 'e': 3.0}]

        # V1 default (fixed -38dB, adaptive_noise=False): background -31dB is louder than -38dB -> untouched
        v1_res = breath.calibrate(clips, str(media), words=words)
        self.assertEqual(v1_res['options']['noise_db'], -38)
        self.assertNotIn('adaptive_noise', v1_res['options'])
        self.assertEqual(v1_res['rows'][0]['status'], 'unchanged')

        # pro_cut opt-in (adaptive_noise=True, trim_interior_pauses=True): estimates ~-28dB and calibrates pauses!
        pro_res = breath.calibrate(
            clips, str(media), words=words,
            trim_interior_pauses=True, interior_pause_min_sec=0.35, adaptive_noise=True,
        )
        self.assertTrue(pro_res['options']['adaptive_noise'])
        self.assertGreaterEqual(pro_res['options']['noise_db'], -36.0)
        self.assertLessEqual(pro_res['options']['noise_db'], -24.0)
        self.assertEqual(pro_res['rows'][0]['status'], 'adjusted')
        self.assertGreaterEqual(len(pro_res['cleaned_candidates']), 2)
        self.assertLess(pro_res['total_seconds'], 2.8)


if __name__ == '__main__':
    unittest.main()
