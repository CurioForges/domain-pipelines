"""统一管线宿主：自动注册真实声明，全域串行执行。"""
import asyncio
import copy
import importlib
import logging
from atelier_sdk import AtelierDomain
from .context import RunContext
from .discovery import discover
from .execution import SerialExecutor
from .execution_records import ExecutionRecords
from .checkpoint_views import checkpoint_summaries
from .framework.checkpoint import clear_checkpoint



class PipelineDomain:
    def __init__(self):
        self.sdk = AtelierDomain('pipelines')
        # vfs:// 拦截必须在**导入任何插件模块之前**打开：插件是 Cython 编译的，模块在导入时
        # 就把 builtins.open 缓存成模块级变量，之后再 patch 对已导入的模块无效（见 runner.py 注释）。
        from . import artifacts
        artifacts.enable(self.sdk)
        self.pipelines = discover()
        self.executor = SerialExecutor()
        self.records = ExecutionRecords(self.sdk)
        self.cleaning = set()
        self.ready = False
        self.owner_epoch = None
        self.revision = 0
        self.registry = None
        self.consumer_instances = {}
        self.engine_owner_epoch = None
        self.engine_revision = 0
        self.engine_capabilities = None
        self.engine_handlers = set()
        self.active_pipeline_handlers = set()
        self.registered_pipeline_handlers = set()
        self.pipeline_handlers = {}
        self.handler_update_lock = asyncio.Lock()
        self.background_tasks = set()
        for name in ('ping', 'describe', 'consumer_ready', 'engine_capability_snapshot',
                     'inspect', 'cancel', 'validate','cleanup'):
            self.sdk.handler(name)(getattr(self, name))
        for name, (_, run) in self.pipelines.items():
            self.register(name, run)
            setup=getattr(importlib.import_module(run.__module__),'register_handlers',None)
            if setup is not None:setup(self.sdk)
        self.static_handler_names = tuple(getattr(self.sdk, '_handlers', {}).keys())

    def register(self, name, run):
        async def execute(msg):
            if not self.ready:
                raise RuntimeError('管线域未就绪')
            if name not in self.registered_pipeline_handlers:
                raise RuntimeError(f'管线处理器不可用: {name}')
            if msg.data['job_id'] in self.cleaning:raise ValueError('任务检查点正在清理')
            loop = asyncio.get_running_loop()
            return await self.executor.execute(name, run, msg, lambda item: RunContext(
                self.sdk, item, loop, msg.data.get('attempt', 1), self.owner_epoch))
        execute.__doc__ = run.__doc__
        self.pipeline_handlers[name] = execute
        return execute

    def ping(self, msg):
        """查询管线域自身状态；不代表模型已加载或推理验收通过。"""
        return {'ready': self.ready, 'domain': 'pipelines', 'concurrency': 1,
                'owner_epoch': self.owner_epoch, 'revision': self.revision,
                'pipeline_count': len(self.registered_pipeline_handlers),
                'available_pipelines': sorted(self.registered_pipeline_handlers)}

    @staticmethod
    def _epoch_number(value, field):
        if not isinstance(value, str) or not value.isdigit() or int(value) < 1:
            raise ValueError(f'{field} 必须是正整数 Runtime instance_id 字符串')
        return int(value)

    async def _runtime_epoch(self):
        info = (await self.sdk.query_runtime(domain='pipelines')).get('domain')
        if not info or info.get('status') != 'Active':
            raise RuntimeError('Kernel Runtime 未确认 pipelines 域 Active')
        return str(self._epoch_number(str(info.get('instance_id')), 'instance_id'))

    def _effective_registry(self):
        capabilities = self.engine_capabilities or {}
        available_languages = set(capabilities.get('translation_target_languages', []))
        available_handlers = set(self.engine_handlers)
        result = []
        for name, (declaration, _) in self.pipelines.items():
            required = set(declaration.get('required_engines', ()))
            if not required.issubset(available_handlers):
                continue
            item = copy.deepcopy(declaration)
            missing_required_option = False
            for field in item.get('create_spec', []):
                if field.get('name') == 'target_lang' and isinstance(field.get('options'), list):
                    field['options'] = [option for option in field['options']
                                        if isinstance(option, dict) and option.get('value') in available_languages]
                    if not field['options']:
                        missing_required_option = True
            if missing_required_option:
                continue
            item['target'] = f'pipelines.{name}'
            result.append(item)
        return result

    def _refresh_registry(self):
        registry = self._effective_registry()
        if self.registry is None:
            self.revision = 1
            changed = True
        elif registry != self.registry:
            self.revision += 1
            changed = True
        else:
            changed = False
        self.registry = registry
        self.active_pipeline_handlers = {item['id'] for item in registry}
        return changed

    def _engine_snapshot_result(self, data):
        """校验并应用 engines 的完整能力快照；engines 是能力真源，不做代际仲裁。"""
        owner_epoch = data.get('owner_epoch')
        self._epoch_number(owner_epoch, 'owner_epoch')
        revision = data.get('revision')
        if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
            raise ValueError('engine capability revision 必须为正整数')
        capabilities = data.get('capabilities')
        languages = capabilities.get('translation_target_languages') if isinstance(capabilities, dict) else None
        if not isinstance(languages, list) or not all(isinstance(item, str) and item for item in languages):
            raise ValueError('translation_target_languages 必须是字符串数组')
        if len(set(languages)) != len(languages):
            raise ValueError('translation_target_languages 不得重复')
        normalized = {'translation_target_languages': sorted(languages)}
        unchanged = (owner_epoch == self.engine_owner_epoch
                     and revision == self.engine_revision
                     and normalized == self.engine_capabilities)
        self.engine_owner_epoch = owner_epoch
        self.engine_revision = revision
        self.engine_capabilities = normalized
        return {'accepted': True, 'unchanged': unchanged}

    async def _query_engine_handlers(self):
        result = await self.sdk.query_handlers(domain='engines', include_inactive=False)
        routes = result.get('routes', []) if isinstance(result, dict) else []
        return {route.split('.', 1)[1] for route in routes
                if isinstance(route, str) and route.startswith('engines.') and '.' in route}

    async def _replace_pipeline_routes(self, desired):
        desired = set(desired)
        if desired == self.registered_pipeline_handlers:
            return False
        async with self.handler_update_lock:
            previous = set(self.registered_pipeline_handlers)
            if desired == previous:
                return False
            for name in desired:
                self.sdk.handler(name)(self.pipeline_handlers[name])
            descriptions = getattr(self.sdk, '_descriptions', {})
            await self.sdk.request('kernel.registry', 'UnregisterHandlers',
                                   params={}, data={}, timeout=10)
            handler_names = sorted(set(self.static_handler_names) | desired)
            self.registered_pipeline_handlers = desired
            try:
                await self.sdk.request(
                    'kernel.registry', 'RegisterHandlers',
                    params={'handlers': handler_names,
                            'descriptions': {name: descriptions.get(name, '')
                                             for name in handler_names}},
                    data={}, timeout=10,
                )
            except Exception:
                self.registered_pipeline_handlers = previous
                restore_names = sorted(set(self.static_handler_names) | previous)
                await self.sdk.request(
                    'kernel.registry', 'RegisterHandlers',
                    params={'handlers': restore_names,
                            'descriptions': {name: descriptions.get(name, '')
                                             for name in restore_names}},
                    data={}, timeout=10,
                )
                raise
            for name in previous - desired:
                self.sdk._handlers.pop(name, None)
                self.sdk._descriptions.pop(name, None)
            return True

    async def _apply_engine_state(self, owner_epoch, capabilities, handlers):
        self.engine_owner_epoch = owner_epoch
        self.engine_capabilities = capabilities
        self.engine_handlers = set(handlers)
        changed = self._refresh_registry()
        routes_changed = await self._replace_pipeline_routes(self.active_pipeline_handlers)
        if self.ready and (changed or routes_changed):
            self._schedule_registry_push('pipeline-registry-capability-update')
        return changed or routes_changed

    async def engine_capability_snapshot(self, msg):
        """接收 engines 的 Durable 能力完整快照，并重算本域端到端管线声明。"""
        # engines 是能力声明真源；消费者只做协议形状校验，不按代际/revision 拒绝。
        handlers = await self._query_engine_handlers()
        result = self._engine_snapshot_result(msg.data)
        await self._apply_engine_state(
            self.engine_owner_epoch, self.engine_capabilities, handlers)
        return {key: value for key, value in result.items() if key != 'registry_changed'}

    def _schedule_registry_push(self, name):
        task = asyncio.create_task(self._push_registry_to_available(), name=name)
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)
        return task

    def _engine_requirements(self):
        """按声明汇总"哪条管线要哪些处理器"，与处理器当前是否就绪无关。

        供给方（引擎域）要靠它在环境全空时也能算出该建哪些环境；如果按可用处理器
        过滤后的注册表来算，就会死锁：没环境→没处理器→管线被过滤→需求为空→不建环境。
        """
        by_pipeline = {}
        for name, (declaration, _) in self.pipelines.items():
            required = declaration.get('required_engines')
            if isinstance(required, (list, tuple)):
                handlers = list(dict.fromkeys(
                    item for item in required if isinstance(item, str) and item))
                if handlers:
                    by_pipeline[name] = handlers
        engines = sorted({handler for handlers in by_pipeline.values() for handler in handlers})
        return {'engines': engines, 'pipelines': by_pipeline}

    async def _push_snapshot(self, target_domain):
        await self._sync_owner_epoch()
        if self.registry is None or self.owner_epoch is None:
            raise RuntimeError('管线声明尚未初始化')
        return (await self.sdk.request(
            f'{target_domain}.pipeline_registry_update', 'Durable',
            data={'owner_epoch': self.owner_epoch, 'revision': self.revision,
                  'pipelines': copy.deepcopy(self.registry),
                  'engine_requirements': self._engine_requirements()}, timeout=10,
        ))['data']

    async def _request_engine_capabilities(self):
        """只有 engines 已 Active 时才请求能力快照；避免向未就绪域盲发。"""
        try:
            info = await self.sdk.query_runtime(domain='engines')
            engine = info.get('domain') if isinstance(info, dict) else None
            if not engine or str(engine.get('status', '')).lower() != 'active':
                self.sdk.logger.debug('engines 尚未 Active，等待域状态事件后重试',
                                       layer='PIPELINES', component='Registry')
                return False
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - 查询失败不阻塞本域启动
            self.sdk.logger.debug(f'查询 engines 运行态失败，等待重试: {error}',
                                  layer='PIPELINES', component='Registry')
            return False
        try:
            await self.sdk.request(
                'engines.consumer_ready', 'Durable',
                data={'consumer_epoch': str(self.owner_epoch)}, timeout=10,
            )
            return True
        except asyncio.CancelledError:
            raise
        except Exception as error:  # noqa: BLE001 - 引擎稍后上线时观察事件会重试
            self.sdk.logger.warn(f'请求 engines 能力快照失败，等待重试: {error}',
                                  layer='PIPELINES', component='Registry')
            return False

    async def _push_registry_to_available(self):
        handlers = await self.sdk.query_handlers()
        consumers = {item['target'].split('.', 1)[0] for item in handlers.get('handlers', [])
                     if item.get('target', '').endswith('.pipeline_registry_update')}
        for domain in sorted(consumers):
            try:
                await self._push_snapshot(domain)
            except asyncio.CancelledError:
                raise
            except Exception as error:
                self.sdk.logger.debug(f'管线声明推送暂不可达 target={domain} err={error}',
                                      layer='PIPELINES', component='Registry')

    async def _sync_owner_epoch(self) -> None:
        """滚动更新的候选实例可能在晋升前读到自己旧的 instance_id；每次对外推送前校准一次。"""
        try:
            epoch = await self._runtime_epoch()
        except Exception:  # noqa: BLE001 - 校准失败就沿用已缓存的值
            return
        if epoch == self.owner_epoch:
            return
        self.owner_epoch = epoch
        if self.registry is None:
            self._refresh_registry()

    async def consumer_ready(self, msg):
        """消费域完成启动或恢复后，请求重放当前完整管线声明。"""
        await self._sync_owner_epoch()
        consumer_epoch = msg.data.get('consumer_epoch')
        self._epoch_number(consumer_epoch, 'consumer_epoch')
        if not self.ready:
            raise RuntimeError('管线声明尚未就绪')
        return await self._push_snapshot(msg.source_domain)

    def describe(self, msg):
        """读取当前完整管线声明：消费者观察到本域上线后直接取值，后续变更仍走 Durable push。"""
        return {
            'pipelines': copy.deepcopy(self.registry or []),
            'owner_epoch': self.owner_epoch,
            'revision': self.revision if self.registry is not None else 0,
            'engine_requirements': self._engine_requirements(),
        }

    async def validate(self, msg):
        """使用本域实际管线的参数规则进行规范化，不在 SDK 中增加业务门槛。"""
        _, run = self.pipelines[msg.data['pipeline']]
        module = importlib.import_module(run.__module__)
        fn = getattr(module, 'validate_params', None)
        params = dict(msg.data.get('params') or {})
        return {'params': await asyncio.to_thread(fn, params) if fn else params}

    async def inspect(self, msg):
        """查询当前排队或运行的管线，按 job_id 可选过滤。"""
        view = msg.data.get('view', 'executions')
        if view in ('job', 'checkpoints', 'runs'):
            job_id = msg.data['job_id']
            result = {}
            if view in ('job', 'runs'):
                result['runs'] = [row['data'] for row in await self.records.rows(job_id=job_id)]
            if view in ('job', 'checkpoints'):
                result['checkpoints'] = await checkpoint_summaries(self.sdk, job_id, msg.data.get('step_name'))
            return result
        if view != 'executions':
            raise ValueError('未知管线查询视图')
        return {'executions': [{'job_id': x.job_id, 'pipeline': x.pipeline,
                                'status': x.status, 'cancel_requested': x.cancel.is_set()}
                               for x in self.executor.current.values()
                               if msg.data.get('job_id') in (None, x.job_id)]}

    async def cancel(self, msg):
        """请求取消本来源域发起的管线，并取消其正在等待的引擎调用。"""
        item = self.executor.cancel(msg.data['job_id'])
        if item is not None and item.engine_message_id:
            await self.sdk.request('engines.cancel', 'Durable', data={'call_id': item.engine_message_id})
        return {'cancel_requested': item is not None}

    async def cleanup(self,msg):
        """任务删除或 scheduler 成功终态确认后幂等清理；保留媒体与执行审计。"""
        success = msg.data.get('reason') == 'succeeded'
        reason = msg.data.get('reason')
        if reason not in ('succeeded', 'deleted'):
            raise ValueError('清理原因必须为 succeeded 或 deleted')
        execution_id = msg.data.get('execution_id') if success else None
        if success and not isinstance(execution_id, str):
            raise ValueError('成功确认必须带 execution_id')
        job_id=msg.data['job_id']
        if job_id in self.executor.current:raise ValueError('管线排队或运行中，不可清理检查点')
        if job_id in self.cleaning:raise ValueError('任务检查点正在清理')
        self.cleaning.add(job_id)
        try:
            if success:
                runs = await self.records.rows(job_id=job_id)
                if not any(row['data'].get('execution_id') == execution_id and
                           row['data']['status'] == 'succeeded' for row in runs):
                    raise ValueError('成功清理缺少对应管线成功执行记录')
            return await clear_checkpoint(self.sdk, job_id, execution_id=execution_id)
        finally:self.cleaning.discard(job_id)

    async def boot(self):
        from domains.pipelines import artifacts
        artifacts.enable(self.sdk)
        self.owner_epoch = await self._runtime_epoch()
        await self.records.recover(self.owner_epoch)
        await self._apply_engine_state(None, None, set())
        self.ready = True
        # engines 的启动广播可能早于本域就绪；主动请它补发一次能力快照。
        # 先置 ready，快照处理器才能把新的端到端声明推给消费者。
        await self._request_engine_capabilities()
        self._refresh_registry()
        # 消费者只负责接收：它们重启后不会来问，这里监听域状态事件补推一次。
        try:
            await self.sdk.subscribe_observer()
            self.sdk.on_observation(self._on_observation)
        except Exception as error:  # noqa: BLE001 - 观察流不可用不阻塞启动
            self.sdk.logger.warn(f'订阅域状态事件失败，消费者重连补推不可用: {error}',
                                 layer='PIPELINES', component='Registry')
        self._schedule_registry_push('pipeline-registry-initial-push')

    def _on_observation(self, event):
        if not isinstance(event, dict) or event.get('message_type') != 'DomainStateSnapshot':
            return
        domains = (event.get('details') or {}).get('domains') or []
        if not domains:
            return
        task = asyncio.create_task(self._push_to_reconnected(domains), name='pipeline-registry-consumer-sync')
        self.background_tasks.add(task)
        task.add_done_callback(self.background_tasks.discard)
        engines = next((item for item in domains if item.get('domain_id') == 'engines'), None)
        if engines is not None and str(engines.get('status', '')).lower() != 'active':
            task = asyncio.create_task(self._drop_engine_state(), name='pipeline-engine-offline')
            self.background_tasks.add(task)
            task.add_done_callback(self.background_tasks.discard)
        elif engines is not None and (self.engine_capabilities is None or self.registry is None):
            task = asyncio.create_task(self._request_engine_capabilities(), name='pipeline-engine-capabilities')
            self.background_tasks.add(task)
            task.add_done_callback(self.background_tasks.discard)

    async def _drop_engine_state(self):
        """引擎域下线（来自域状态事件，不是轮询）：撤销依赖引擎的管线处理器。"""
        if self.engine_capabilities is None and not self.engine_handlers:
            return
        self.engine_revision = 0
        await self._apply_engine_state(None, None, set())

    async def _push_to_reconnected(self, domains):
        """消费者实例变化（重启/新上线）时补推一次完整声明；消费者自己不发请求。"""
        try:
            handlers = await self.sdk.query_handlers()
            consumers = {item['target'].split('.', 1)[0] for item in handlers.get('handlers', [])
                         if item.get('target', '').endswith('.pipeline_registry_update')}
        except Exception:  # noqa: BLE001
            return
        active = {item.get('domain_id'): str(item.get('instance_id'))
                  for item in domains if str(item.get('status', '')).lower() == 'active'}
        for domain in sorted(consumers):
            instance = active.get(domain)
            if instance is None or self.consumer_instances.get(domain) == instance:
                continue
            self.consumer_instances[domain] = instance
            try:
                await self._push_snapshot(domain)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - 单个消费者失败不影响其它
                self.sdk.logger.debug(f'管线声明补推失败 target={domain} err={error}',
                                      layer='PIPELINES', component='Registry')

    async def close(self):
        for task in list(self.background_tasks):
            task.cancel()
        if self.background_tasks:
            await asyncio.gather(*self.background_tasks,return_exceptions=True)
        self.executor.shutdown()
        for item in list(self.executor.current.values()):
            if item.engine_message_id:
                await self.sdk.request('engines.cancel', 'Durable', data={'call_id': item.engine_message_id})

    async def serve(self):
        await self.sdk.run_async(on_start=self.boot, on_close=self.close)


async def main():
    await PipelineDomain().serve()
