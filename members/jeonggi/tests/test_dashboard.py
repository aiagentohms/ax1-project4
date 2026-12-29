import unittest
from tempfile import TemporaryDirectory
from pathlib import Path
import sqlite3
from contextlib import closing
from jeonggi_workflow.dashboard import snapshot, render
from jeonggi_workflow.observation import Relay, measured
from unittest.mock import patch


class DashboardTests(unittest.TestCase):
    def test_missing(self) -> None:
        with TemporaryDirectory() as d:
            root = Path(d)
            self.assertIn('관측 시작 전', render(snapshot(root/'db', root/'q')))
            self.assertFalse(list(root.iterdir()))

    def test_reassignment_and_sampling(self) -> None:
        with TemporaryDirectory() as d:
            db, q = Path(d)/'db', Path(d)/'q'
            relay = Relay(db, q, 10)
            with closing(sqlite3.connect(db)) as c:
                c.executescript('''CREATE TABLE slack_intake_runs(run_id,status);
                    CREATE TABLE slack_intake_events(run_id,sequence,kind,recorded_at);
                    CREATE TABLE extraction_attempts(run_id,trial,status,started_at,finished_at,model_elapsed_ms,model_load_ms,input_tokens,output_tokens);
                    INSERT INTO extraction_attempts VALUES('private-run',1,'SUCCEEDED',13,14,700,100,21215,321),
                    ('other',1,'SUCCEEDED',15,16,700,100,99999,444);
                    CREATE TABLE job_versions(run_id,item,version,approved,sent,replied,reason,state);
                    INSERT INTO slack_intake_runs VALUES('private-run','APPROVED');
                    INSERT INTO slack_intake_events VALUES('private-run',1,'APPROVED',12);
                    INSERT INTO job_versions VALUES('private-run',1,1,15,16,18,'private-reason','REVIEW'),
                    ('private-run',1,2,19,20,NULL,NULL,'WAIT');''')
            with patch('jeonggi_workflow.observation._ACTIVE', relay.samples):
                with measured('private-run','llm.inference'):
                    from jeonggi_workflow.observation import report_metrics
                    report_metrics({'llm_decode_milli_tps': 12345})
            relay.tick(lambda _: None)
            relay.tick(lambda _: None)
            data = snapshot(db, q)
            self.assertEqual(data['waiting'], 1)
            self.assertEqual(data['sent'], 2)
            self.assertEqual(data['review'], 1)
            self.assertEqual(data['decode'], [12345])
            self.assertEqual(data['input_tokens'], 21215)
            self.assertEqual(data['output_tokens'], 321)
            from jeonggi_workflow.dashboard import refresh
            target = Path(d)/'dashboard.html'
            refresh(db, q, target)
            page = target.read_text(encoding='utf-8')
            self.assertIn('21,215', page)
            self.assertIn('http-equiv="refresh"', page)
            with closing(sqlite3.connect(db)) as c:
                c.execute('UPDATE extraction_attempts SET input_tokens=NULL')
                c.commit()
            refresh(db, q, target)
            self.assertNotIn('21,215', target.read_text(encoding='utf-8'))
            self.assertNotIn('private-', render(data))
