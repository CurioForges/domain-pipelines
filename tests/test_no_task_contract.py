import ast
import json
from pathlib import Path
import unittest


class NoTaskContractTests(unittest.TestCase):
    def test_boot_and_owned_sources_have_no_retired_domain_dependency(self):
        root=Path(__file__).resolve().parents[3]
        self.assertFalse((root/'domains/task').exists())
        boot=json.loads((root/'kernel_boot.json').read_text())
        self.assertNotIn('task',[domain['domain_id'] for domain in boot['domains']])
        for name in ('pipelines','scheduler','daemons'):
            for path in (root/'domains'/name).rglob('*.py'):
                if any(part in ('tests','__pycache__','.git') for part in path.parts):continue
                tree=ast.parse(path.read_text())
                for node in ast.walk(tree):
                    if isinstance(node,ast.Constant) and isinstance(node.value,str):
                        self.assertNotIn(node.value,('task.run','task.cancel','task.inspect',
                            'task.validate','task.progress','task.job_deleted','task_kernel_runs',
                            'task_job_checkpoints','task_digest_settings','pipelines_checkpoint_migrations'),str(path))

    def test_owned_handlers_have_no_source_permission_gate(self):
        root=Path(__file__).resolve().parents[3]
        for name in ('pipelines','scheduler','daemons'):
            tree=ast.parse((root/'domains'/name/'domain.py').read_text())
            for node in ast.walk(tree):
                if isinstance(node,ast.If) and any(isinstance(x,ast.Attribute) and x.attr=='source_domain'
                                                  for x in ast.walk(node.test)):
                    forbidden=[x for child in node.body for x in ast.walk(child)
                               if isinstance(x,ast.Name) and x.id=='PermissionError']
                    self.assertFalse(forbidden,name)
