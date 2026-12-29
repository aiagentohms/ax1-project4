"""관측 실패와 업무 상태를 분리한다."""
import json
from pathlib import Path

from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from jeonggi_workflow.observation import Relay, measured, observe
from jeonggi_workflow.storage.slack_intake import IntakeStore


class ObservationTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'state.sqlite3'
        self.store = IntakeStore(self.path)
        self.queue = self.path.with_name('queue.sqlite3')
        self.run_id = 'a' * 32
        self.sent = []

    def event(self, name: str, at: int) -> None:
        with self.store._connect() as db:
            db.execute("INSERT OR IGNORE INTO slack_intake_runs(run_id,shortcut_key,team_id,user_id,policy_version,status,expires_at) VALUES(?,?,'T','U','v','WAITING_APPROVAL',100)", (self.run_id, self.run_id))
            if name == 'APPROVED':
                db.execute("UPDATE slack_intake_runs SET status='APPROVED' WHERE run_id=?", (self.run_id,))
            self.store._event(db, self.run_id, name, at)

    def test_gate_privacy_wait_and_replay(self) -> None:
        self.event('WAITING_APPROVAL', 1)
        relay = Relay(self.path, self.queue, 2)
        relay.tick(self.sent.append)
        self.assertFalse(self.sent)
        self.event('APPROVED', 3)
        self.event('private-data', 4)
        self.event('SPEAKER_REVIEW_WAITING', 5)
        self.event('SPEAKER_REVIEW_CONFIRMED', 8)
        relay.tick(self.sent.append)
        Relay(self.path, self.queue, 10).tick(self.sent.append)
        self.assertEqual(len(self.sent), 1)
        raw = json.dumps(self.sent)
        self.assertNotIn('private-data', raw)
        self.assertNotIn(self.run_id, raw)
        wait = next(s for s in self.sent[0] if s['name'] == 'wait.speaker')
        self.assertEqual(int(wait['endTimeUnixNano']) - int(wait['startTimeUnixNano']), 3000000000)

    def test_no_history_and_bounded_retries(self) -> None:
        self.event('APPROVED', 1)
        relay = Relay(self.path, self.queue, 2)
        relay.tick(self.sent.append)
        self.assertFalse(self.sent)
        self.run_id = 'b' * 32
        self.event('APPROVED', 3)
        def offline(batch: list) -> None:
            self.sent.append(batch)
            raise TimeoutError
        for _ in range(6):
            relay.tick(offline)
        self.assertEqual(len(self.sent), 3)
        self.assertEqual(self.sent[0], self.sent[-1])

    def test_failure_does_not_change_exception(self) -> None:
        with self.assertRaisesRegex(ValueError, 'original'):
            with measured(self.run_id, 'calendar.create'):
                raise ValueError('original')
        with observe(self.path, self.path.with_name('missing')):
            pass

    def test_timed_failure_and_approval(self) -> None:
        self.event('APPROVED', 3)
        relay = Relay(self.path, self.queue, 2)
        with patch('jeonggi_workflow.observation._ACTIVE', relay.samples):
            with measured('unapproved', 'llm.load'):
                pass
            with self.assertRaises(ValueError), measured(self.run_id, 'calendar.create'):
                raise ValueError('private-data')
        relay.tick(self.sent.append)
        root, failure = self.sent[0]
        self.assertEqual(failure['parentSpanId'], root['spanId'])
        self.assertEqual(failure['name'], 'calendar.create')
        self.assertEqual(failure['status']['code'], 2)
        self.assertNotIn('private-data', json.dumps(failure))

    def test_speech_model_and_assignment(self) -> None:
        self.event('APPROVED', 3)
        with self.store._connect() as db:
            db.executescript('''CREATE TABLE job_versions(run_id,item,version,approved,sent,replied,reason,state);
                CREATE TABLE speech_audit_events(run_id,sequence,stage,state,occurred_at,elapsed_ms,audio_ms);
                CREATE TABLE extraction_attempts(run_id,trial,status,started_at,finished_at,model_elapsed_ms,model_load_ms,input_tokens,output_tokens);''')
            db.execute("INSERT INTO job_versions VALUES(?,1,2,10,11,13,'private-data','REVIEW')", (self.run_id,))
            db.execute("INSERT INTO speech_audit_events VALUES(?,1,'asr','SUCCEEDED',8,500,1000)", (self.run_id,))
            db.execute("INSERT INTO extraction_attempts VALUES(?,1,'SUCCEEDED',8,9,700,100,45,12)", (self.run_id,))
        Relay(self.path, self.queue, 2).tick(self.sent.append)
        raw = json.dumps(self.sent)
        for name in ('speech.asr', 'llm.extract', 'assignment.sent', 'assignment.review', 'assignment.reassigned', 'input_tokens'):
            self.assertIn(name, raw)
        self.assertNotIn('private-data', raw)
