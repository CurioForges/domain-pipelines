import unittest
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from domains.pipelines.domain import PipelineDomain
from domains.pipelines.execution import SerialExecutor
from domains.pipelines.handler_contracts import CONTRACTS


def _pipeline(options=None):
    field = {'name': 'target_lang', 'options': options or [
        {'value': 'zh', 'label': '简体中文'}, {'value': 'en', 'label': 'English'}]}
    return {'id': 'video_translate', 'create_spec': [field], 'required_engines':['TranslationEngine'], 'dedup_by_video_url': True}


class _SDK:
    def __init__(self):
        self.calls = []
        self._handlers = {'ping': lambda msg: None}
        self._contracts = [{**CONTRACTS["ping"], "name":"ping"}]
        self.runtime = SimpleNamespace(get_domain=AsyncMock(return_value={'status':'Active','instance_id':3}))
        self.logger = SimpleNamespace(warning=Mock(), warn=Mock(), debug=Mock())

    def handler(self,name,contract):
        def register(fn):
            self._handlers[name]=fn
            self._contracts.append({**contract, "name":name})
            return fn
        return register

    async def query_handlers_async(self, **kwargs):
        return {'routes':['engines.TranslationEngine'], 'handlers':[{'target':'scheduler.pipeline_registry_update'},{'target':'custom.pipeline_registry_update'}]}

    async def query_handlers(self, **kwargs):
        return await self.query_handlers_async(**kwargs)

    def enable_file_interception(self):
        return None

    async def request(self, target, message_type, **kwargs):
        self.calls.append((target, message_type, kwargs))
        return {'data': {'accepted': True}}


class PipelineRegistryTests(unittest.IsolatedAsyncioTestCase):
    def make_domain(self):
        domain = object.__new__(PipelineDomain)
        domain.pipelines = {'video_translate': (_pipeline(), object())}
        domain.owner_epoch = '8'
        domain.revision = 0
        domain.registry = None
        domain.engine_owner_epoch = None
        domain.engine_revision = 0
        domain.engine_capabilities = None
        domain.ready = False
        domain.engine_handlers = set()
        domain.active_pipeline_handlers = set()
        domain.registered_pipeline_handlers = set()
        domain.pipeline_handlers = {'video_translate': lambda msg: None}
        domain.handler_update_lock = asyncio.Lock()
        domain.background_tasks = set()
        domain.watch_task = None
        domain.records = SimpleNamespace(recover=AsyncMock())
        domain.sdk = _SDK()
        return domain

    async def test_intersects_engine_languages_and_versions_snapshot_changes(self):
        domain = self.make_domain()
        first = SimpleNamespace(source_domain='engines', data={
            'owner_epoch': '3', 'revision': 1,
            'capabilities': {'translation_target_languages': ['zh']},
        })

        result = await domain.engine_capability_snapshot(first)

        self.assertTrue(result['accepted'])
        self.assertEqual(domain.revision, 1)
        self.assertEqual(domain.registry[0]['create_spec'][0]['options'], [
            {'value': 'zh', 'label': '简体中文'}])

        duplicate = await domain.engine_capability_snapshot(first)
        self.assertTrue(duplicate['unchanged'])
        self.assertEqual(domain.revision, 1)

        changed = SimpleNamespace(source_domain='engines', data={
            'owner_epoch': '3', 'revision': 2,
            'capabilities': {'translation_target_languages': ['en']},
        })
        await domain.engine_capability_snapshot(changed)
        self.assertEqual(domain.revision, 2)
        self.assertEqual(domain.registry[0]['create_spec'][0]['options'], [
            {'value': 'en', 'label': 'English'}])

    async def test_consumer_ready_replays_exact_durable_snapshot(self):
        domain = self.make_domain()
        domain.ready = True
        domain.revision = 4
        domain.registry = [_pipeline()]
        message = SimpleNamespace(source_domain='web', data={'consumer_epoch': '12'})

        result = await domain.consumer_ready(message)

        self.assertEqual(result, {'accepted': True})
        target, message_type, kwargs = domain.sdk.calls[0]
        self.assertEqual((target, message_type), ('web.pipeline_registry_update', 'Durable'))
        self.assertEqual(kwargs['data']['owner_epoch'], '8')
        self.assertEqual(kwargs['data']['revision'], 4)
        self.assertEqual(kwargs['data']['pipelines'], domain.registry)

    async def test_consumer_ready_accepts_any_internal_consumer(self):
        domain = self.make_domain()
        message = SimpleNamespace(source_domain='engines', data={'consumer_epoch': '2'})
        domain.ready=True
        domain.registry=[]
        result=await domain.consumer_ready(message)
        self.assertTrue(result['accepted'])
        self.assertEqual(domain.sdk.calls[-1][0],'engines.pipeline_registry_update')

    async def test_snapshot_carries_engine_requirements(self):
        domain = self.make_domain()
        domain.ready = True
        domain.engine_handlers = {'TranslationEngine'}
        domain.registry = domain._effective_registry()
        await domain.consumer_ready(SimpleNamespace(source_domain='engines', data={'consumer_epoch': '9'}))
        data = domain.sdk.calls[-1][2]['data']
        self.assertEqual(data['engine_requirements'], {
            'engines': ['TranslationEngine'],
            'pipelines': {'video_translate': ['TranslationEngine']}})

    async def test_requirements_survive_filtered_registry(self):
        """环境还没建时管线会被过滤，但需求必须照旧上报，否则供给链路死锁。"""
        domain = self.make_domain()
        domain.ready = True
        domain.engine_handlers = set()
        domain.registry = []
        await domain.consumer_ready(SimpleNamespace(source_domain='engines', data={'consumer_epoch': '9'}))
        data = domain.sdk.calls[-1][2]['data']
        self.assertEqual(data['pipelines'], [])
        self.assertEqual(data['engine_requirements']['engines'], ['TranslationEngine'])

    async def test_registry_keeps_declared_requirements_for_consumers(self):
        domain = self.make_domain()
        await domain.engine_capability_snapshot(SimpleNamespace(source_domain='engines', data={
            'owner_epoch': '3', 'revision': 1,
            'capabilities': {'translation_target_languages': ['zh']}}))
        self.assertEqual(domain.registry[0]['required_engines'], ['TranslationEngine'])

    async def test_declared_file_source_selects_the_schema_independently_of_route_name(self):
        domain = self.make_domain()
        domain.ready = True
        domain.cleaning = set()
        domain.executor = SerialExecutor()
        domain.pipelines['fixture'] = ({
            'id': 'fixture',
            'create_spec': [{'name': 'source_file', 'type': 'file',
                             'label': '本地视频', 'required': False}],
        }, object())
        runner = Mock(return_value={})
        domain.register('video_translate', Mock())
        domain.register('fixture', runner)
        await domain._replace_pipeline_routes({'video_translate', 'fixture'})

        messages = {entry['name']: entry['messages'][0] for entry in domain.sdk._contracts}
        with_file = messages['fixture']
        without_file = messages['video_translate']
        self.assertIn('source_file', with_file['data_schema']['properties']['row']['properties'])
        self.assertNotIn('source_file', without_file['data_schema']['properties']['row']['properties'])
        self.assertNotIn('source_file', without_file['example']['data']['row'])
        payload = with_file['example']['data']
        ctx = Mock(admit=AsyncMock(), started=AsyncMock(), completed=AsyncMock())
        msg = SimpleNamespace(data=payload, message_id='fixture-run', source_domain='scheduler')
        with patch('domains.pipelines.domain.RunContext', return_value=ctx):
            result = await domain.sdk._handlers['fixture'](msg)

        self.assertEqual(result['outcome'], 'succeeded')
        sent, runner_ctx = runner.call_args.args
        self.assertIs(runner_ctx, ctx)
        self.assertIs(sent['row']['source_file'], payload['row']['source_file'])
        self.assertEqual(sent['row']['video_url'], '')

    async def test_invalid_addition_keeps_existing_routes_and_callbacks(self):
        domain = self.make_domain()
        original = list(domain.sdk._contracts)
        request = domain.sdk.request
        async def reject_registration(target, message_type, **kwargs):
            if message_type == 'RegisterHandlers':
                self.assertEqual([item['name'] for item in kwargs['params']['handlers']],
                                 ['ping', 'video_translate'])
                raise ValueError('contract_invalid')
            return await request(target, message_type, **kwargs)
        domain.sdk.request = AsyncMock(side_effect=reject_registration)
        with self.assertRaisesRegex(ValueError, 'contract_invalid'):
            await domain._replace_pipeline_routes({'video_translate'})
        self.assertEqual(domain.sdk._contracts, original)
        self.assertEqual(set(domain.sdk._handlers), {'ping'})
        self.assertEqual(domain.registered_pipeline_handlers, set())
        domain.sdk.request.assert_awaited_once()

    async def test_engine_offline_revokes_only_pipeline_route_and_keeps_domain_ready(self):
        domain = self.make_domain()
        domain.ready = True
        await domain.engine_capability_snapshot(SimpleNamespace(source_domain='engines', data={
            'owner_epoch':'3','revision':1,'capabilities':{'translation_target_languages':['zh']}}))
        self.assertEqual(domain.registered_pipeline_handlers, {'video_translate'})
        domain.sdk.runtime.get_domain.return_value = {'status':'Stopped'}
        await domain._drop_engine_state()
        self.assertTrue(domain.ready)
        self.assertEqual(domain.registered_pipeline_handlers,set())
        self.assertNotIn('video_translate', domain.sdk._handlers)
        self.assertIn('ping',domain.sdk._handlers)
        await asyncio.gather(*domain.background_tasks)

    async def test_engine_snapshot_is_accepted_from_source_without_generation_arbitration(self):
        domain = self.make_domain()
        domain.sdk.runtime.get_domain.return_value = {'status':'Active','instance_id':4}
        result = await domain.engine_capability_snapshot(SimpleNamespace(source_domain='engines', data={
            'owner_epoch':'3','revision':99,'capabilities':{'translation_target_languages':['zh']}}))
        self.assertTrue(result['accepted'])
        self.assertEqual(domain.engine_owner_epoch, '3')
        self.assertEqual(domain.engine_capabilities, {'translation_target_languages':['zh']})

    async def test_language_change_with_same_route_publishes_new_registry(self):
        domain = self.make_domain()
        domain.ready=True
        for rev,lang in [(1,'zh'),(2,'en')]:
            await domain.engine_capability_snapshot(SimpleNamespace(source_domain='engines', data={
                'owner_epoch':'3','revision':rev,'capabilities':{'translation_target_languages':[lang]}}))
            await asyncio.gather(*domain.background_tasks)
        pushes=[c for c in domain.sdk.calls if c[0]=='scheduler.pipeline_registry_update']
        self.assertEqual(len(pushes),2)
        self.assertEqual(pushes[-1][2]['data']['pipelines'][0]['create_spec'][0]['options'][0]['value'],'en')

    async def test_boot_without_engine_is_independently_ready(self):
        domain=self.make_domain()
        domain._runtime_epoch=AsyncMock(return_value='8')
        domain._engine_health_loop=AsyncMock()
        await domain.boot()
        self.assertTrue(domain.ping(None)['ready'])
        self.assertEqual(domain.ping(None)['available_pipelines'],[])
        if domain.watch_task is not None:
            await domain.watch_task
        await asyncio.gather(*domain.background_tasks)


if __name__ == '__main__':
    unittest.main()
