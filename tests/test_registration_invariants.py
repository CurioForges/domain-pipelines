"""Fixed requirements: unchanged registration policy and local pipeline business source."""
import ast
import hashlib
import json
from pathlib import Path
import unittest


class RegistrationInvariantTests(unittest.TestCase):
    def test_registration_decisions_match_reviewed_baseline(self):
        fixture = json.loads((Path(__file__).parent/'fixtures/registration.json').read_text())
        domain = ast.parse((Path(__file__).parents[1]/'domain.py').read_text())
        functions = {n.name: ast.dump(n, include_attributes=False) for n in ast.walk(domain)
                     if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))}
        for name, digest in fixture['methods'].items():
            self.assertEqual(hashlib.sha256(functions[name].encode()).hexdigest(),digest,name)
        root = Path(__file__).parents[1]
        context = ast.parse((root/'context.py').read_text())
        call_engine = next(n for n in ast.walk(context) if isinstance(n,ast.FunctionDef) and n.name=='call_engine')
        self.assertEqual(hashlib.sha256(ast.dump(call_engine,include_attributes=False).encode()).hexdigest(),
                         fixture['engine_call_ast_sha256'])
        for relative, digest in fixture['files'].items():
            self.assertEqual(hashlib.sha256((root/relative).read_bytes()).hexdigest(),digest,relative)

    def test_all_video_context_reads_are_declared_as_effective_inputs(self):
        from domains.pipelines.definitions.video.checkpoint_inputs import _KEYS, _EXTERNAL_KEYS
        base = Path(__file__).parents[1]/'definitions/video/steps'
        for path in base.glob('s*.py'):
            tree = ast.parse(path.read_text())
            classes = [node for node in tree.body if isinstance(node,ast.ClassDef)
                       and any(isinstance(b,ast.Name) and b.id=='PipelineStep' for b in node.bases)]
            for cls in classes:
                reads = {call.args[0].value for call in ast.walk(cls) if isinstance(call,ast.Call)
                         and isinstance(call.func,ast.Attribute) and isinstance(call.func.value,ast.Name)
                         and call.func.value.id=='ctx' and call.func.attr in ('get','require','has')
                         and call.args and isinstance(call.args[0],ast.Constant)}
                missing = reads-set(_KEYS[cls.name])-set(_EXTERNAL_KEYS.get(cls.name, ()))
                self.assertFalse(missing,(cls.name,missing))
