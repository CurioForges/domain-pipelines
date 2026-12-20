"""Fixed requirements: unchanged registration policy and local pipeline business source."""
import ast
import hashlib
import json
from pathlib import Path
import unittest


class RegistrationInvariantTests(unittest.TestCase):
    def test_registration_decisions_match_reviewed_baseline(self):
        # 显式 UTF-8：中文 Windows 的默认编码是 GBK，不指定会直接读不动源码（测试形同虚设）。
        fixture = json.loads((Path(__file__).parent/'fixtures/registration.json').read_text(encoding='utf-8'))
        domain = ast.parse((Path(__file__).parents[1]/'domain.py').read_text(encoding='utf-8'))
        functions = {n.name: ast.dump(n, include_attributes=False) for n in ast.walk(domain)
                     if isinstance(n,(ast.FunctionDef,ast.AsyncFunctionDef))}
        for name, digest in fixture['methods'].items():
            self.assertIn(name, functions, f'{name} 已不存在，请同步更新基线')
            self.assertEqual(hashlib.sha256(functions[name].encode()).hexdigest(),digest,name)
        root = Path(__file__).parents[1]
        context = ast.parse((root/'context.py').read_text(encoding='utf-8'))
        call_engine = next(n for n in ast.walk(context) if isinstance(n,ast.FunctionDef) and n.name=='call_engine')
        self.assertEqual(hashlib.sha256(ast.dump(call_engine,include_attributes=False).encode()).hexdigest(),
                         fixture['engine_call_ast_sha256'])
        for relative, digest in fixture['files'].items():
            # 固定源码内容，忽略 Git 在 Windows 检出时的换行转换。
            source = (root/relative).read_bytes().replace(b'\r\n', b'\n')
            self.assertEqual(hashlib.sha256(source).hexdigest(),digest,relative)

    def test_video_runner_does_not_project_inputs_for_checkpoint_reuse(self):
        root = Path(__file__).parents[1]
        runner = (root/'definitions/video/runner.py').read_text(encoding='utf8')
        executor = (root/'framework/step_executor.py').read_text(encoding='utf8')
        self.assertNotIn('input_policy', runner)
        self.assertNotIn('file_inputs', executor)
        self.assertNotIn('input_policy', executor)
