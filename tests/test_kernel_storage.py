"""Real Rust Kernel/SDK persistence across process restarts, on isolated test data."""
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path


class NativeKernelTests(unittest.TestCase):
    def test_restart_resume_and_terminal_commit_before_cleanup(self):
        source = Path(__file__).resolve().parents[1]
        root = source.parent.parent
        kernel = os.environ.get('ATELIER_TEST_KERNEL') or str(root/'runtime/atelier-kernel')
        tmp = source/'tmp'
        tmp.mkdir(exist_ok=True)
        with tempfile.TemporaryDirectory(dir=tmp, prefix='checkpoint-kernel-') as temp:
            folder = Path(temp)
            for phase in (1, 2):
                spec = {'db_path':str(folder/'kernel.db'),'web_ui_enabled':False,'domains':[
                    {'domain_id':role,'command':sys.executable,
                     'args':['-m','domains.pipelines.tests.kernel_probe',role,str(phase),str(folder)],
                     'working_dir':str(source)} for role in ('pipelines','scheduler')]}
                config = folder/'boot.json'
                config.write_text(json.dumps(spec))
                result_path = folder/f'result-{phase}.json'
                with (folder/f'kernel-{phase}.log').open('w') as log:
                    process = subprocess.Popen([kernel,'--config',str(config),'--headless'],
                                               cwd=source,stdout=log,stderr=subprocess.STDOUT)
                    try:
                        deadline = time.monotonic()+35
                        while not result_path.exists() and process.poll() is None and time.monotonic()<deadline:
                            time.sleep(.05)
                        if not result_path.exists():
                            self.fail((folder/f'kernel-{phase}.log').read_text(encoding='utf-8', errors='replace')[-10000:])
                        data = json.loads(result_path.read_text(encoding='utf-8'))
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
