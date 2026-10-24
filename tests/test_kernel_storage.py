"""Real Rust Kernel/SDK persistence across process restarts, on isolated test data."""
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path


class NativeKernelTests(unittest.TestCase):
    def test_restart_resume_and_terminal_commit_before_cleanup(self):
        root = Path(__file__).resolve().parents[3]
        with tempfile.TemporaryDirectory(dir=root / 'tmp', prefix='checkpoint-kernel-') as temp:
            folder = Path(temp)
            for phase in (1, 2):
                spec = {'db_path':str(folder/'kernel.db'),'web_ui_enabled':False,'domains':[
                    {'domain_id':role,'command':str(root/'.venv/bin/python'),
                     'args':['-m','domains.pipelines.tests.kernel_probe',role,str(phase),str(folder)],
                     'working_dir':str(root)} for role in ('pipelines','task','scheduler')]}
                config = folder/'boot.json'
                config.write_text(json.dumps(spec))
                result_path = folder/f'result-{phase}.json'
                with (folder/f'kernel-{phase}.log').open('w') as log:
                    process = subprocess.Popen([str(root/'runtime/atelier-kernel'),'--config',str(config),'--headless'],
                                               cwd=root,stdout=log,stderr=subprocess.STDOUT)
                    try:
                        deadline = time.monotonic()+35
                        while not result_path.exists() and process.poll() is None and time.monotonic()<deadline:
                            time.sleep(.05)
                        if not result_path.exists():
                            self.fail((folder/f'kernel-{phase}.log').read_text()[-10000:])
                        data = json.loads(result_path.read_text())
                    finally:
                        process.terminate()
                        try:
                            process.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            process.kill()
                            process.wait(timeout=5)
                self.assertEqual(data['before_count'],1)
                if phase==1:
                    self.assertEqual(data['before_steps'],2)
                    self.assertEqual(data['status'],'running')
                else:
                    self.assertEqual(data['outcome']['outcome'],'succeeded')
                    self.assertEqual(data['outcome']['result']['calls'],['third'])
                    self.assertEqual(data['outcome']['result']['value'],17)
                    self.assertEqual(data['before_steps'],3)
                    self.assertEqual(data['after_count'],0)
                    self.assertEqual(data['status'],'succeeded')
                    self.assertIsNone(data['pending'])
                    self.assertEqual(data['audit_statuses'],['failed','succeeded'])
