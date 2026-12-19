import asyncio
import json
from pathlib import Path
import py_compile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from domains.pipelines import discovery
from domains.pipelines.domain import PipelineDomain


class PluginDiscoveryTests(unittest.TestCase):
    def test_external_plugin_registers_hook_on_manifest_module(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / 'fixture'
            path.mkdir()
            source = path / 'entry.py'
            source.write_text(
                "PLUGIN_ABI = 1\n"
                "DEFINITION = {'id': 'fixture'}\n"
                "def run(data, ctx): pass\n"
                "run.__module__ = 'unimportable_fixture_implementation'\n"
                "def register_handlers(sdk): sdk.fixture_hook()\n"
                "def validate_params(params): return {**params, 'fixture': True}\n",
                encoding='utf-8',
            )
            py_compile.compile(str(source), cfile=str(path / 'entry.pyc'), doraise=True)
            source.unlink()
            (path / 'manifest.json').write_text(json.dumps({
                'id': 'fixture', 'abi': 1, 'module': 'fixture_entry', 'file': 'entry.pyc',
            }), encoding='utf-8')

            sdk = Mock()
            with (patch.object(discovery, '_source_plugins', return_value={}),
                  patch.object(discovery, '_plugin_root', return_value=root),
                  patch('domains.pipelines.domain.AtelierDomain', return_value=sdk),
                  patch('domains.pipelines.artifacts.enable')):
                host = PipelineDomain()

            sdk.fixture_hook.assert_called_once_with()
            self.assertIn('fixture', host.pipeline_handlers)
            msg = SimpleNamespace(data={'pipeline': 'fixture', 'params': {'value': 1}})
            self.assertEqual(asyncio.run(host.validate(msg)), {'params': {'value': 1, 'fixture': True}})
