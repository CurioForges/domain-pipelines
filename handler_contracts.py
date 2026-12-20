"""Contracts for pipeline-host messages and its execution envelope."""
TEXT = {"type": "string"}
ID = {"type": "string", "minLength": 1}
INT = {"type": "integer"}
COUNT = {"type": "integer", "minimum": 0}
POSITIVE = {"type": "integer", "minimum": 1}
NUM = {"type": "number"}
BOOL = {"type": "boolean"}
MAP = {"type": "object"}
EMPTY = {"const": {}}
NULL_TEXT = {"type": ["string", "null"]}
EPOCH = {"type": "string", "pattern": "^[1-9][0-9]*$"}


def array(items):
    return {"type": "array", "items": items}


def obj(properties, required=None, *, open_record=False):
    return {"type": "object", "properties": properties,
            "required": list(properties) if required is None else required,
            "additionalProperties": open_record}


def contract(purpose, message_type, data_schema, result_schema, data, result):
    return {"purpose": purpose, "version": 1, "messages": [{
        "message_type": message_type, "params_schema": EMPTY,
        "data_schema": data_schema, "result_schema": result_schema,
        "example": {"params": {}, "data": data, "result": result},
    }]}


STRINGS = array(TEXT)
JOB = {"job_id": ID}
JOB_EXAMPLE = {"job_id": "fixture-job"}
JOB_VIEW = obj({"job_id": ID, "pipeline": ID, "status": TEXT, "cancel_requested": BOOL})
JOB_RUN = obj({"job_id": ID, "pipeline": ID, "status": TEXT, "attempt": POSITIVE,
               "execution_id": ID, "source_domain": ID, "owner_epoch": EPOCH, "created_at": NUM},
              ["job_id", "pipeline", "status", "attempt", "execution_id"], open_record=True)
CHECKPOINT = obj({**JOB, "record_id": ID, "step_name": NULL_TEXT, "created_at": NUM,
                  "artifacts": array(MAP), "output_summary": obj({"type": TEXT}, open_record=True),
                  "outputs_omitted": BOOL, "output_preview": TEXT, "truncated": BOOL, "original_bytes": COUNT},
                 ["job_id", "record_id", "step_name", "created_at", "artifacts", "output_summary", "outputs_omitted"])
PIPELINE = obj({"id": ID, "target": TEXT, "label": TEXT, "defaults": MAP,
                "required_engines": STRINGS, "create_spec": array(MAP)}, ["id"], open_record=True)
REQUIREMENTS = obj({"engines": STRINGS, "pipelines": {"type": "object", "additionalProperties": STRINGS}})
ANNOUNCEMENT = obj({"accepted": {"const": True}, "pipeline_count": COUNT,
                    "revision": POSITIVE, "environment_plan": MAP, "unchanged": BOOL},
                   ["accepted"], open_record=True)
EXECUTION_ROW = obj({**JOB, "task_type": ID, "video_url": TEXT, "target_lang": TEXT,
                     "pipeline_params": {"type": ["object", "null"]}}, [], open_record=True)
EXECUTION_DATA = obj({**JOB, "attempt": POSITIVE, "row": EXECUTION_ROW, "params": MAP}, ["job_id"])
FILE_SOURCE_EXECUTION_ROW = {
    **EXECUTION_ROW,
    "properties": {**EXECUTION_ROW["properties"],
                   "source_file": obj({"owner": ID, "virtual_path": ID})},
    "oneOf": [
        {"required": ["video_url"], "properties": {"video_url": ID},
         "not": {"required": ["source_file"]}},
        {"required": ["source_file"], "properties": {"video_url": {"const": ""}}},
    ],
}
FILE_SOURCE_EXECUTION_DATA = {
    **EXECUTION_DATA, "required": ["job_id", "row"],
    "properties": {**EXECUTION_DATA["properties"], "row": FILE_SOURCE_EXECUTION_ROW},
}
EXECUTION_RESULT = obj({
    **JOB, "attempt": POSITIVE, "execution_id": ID, "error": TEXT,
    "outcome": {"enum": ["succeeded", "failed", "cancelled"]},
    "result": obj({"video_duration_sec": NUM, "artifacts": MAP}, [], open_record=True),
})


def execution_contract(name, declaration):
    """Describe the execution envelope and any route-specific input fields."""
    schema = EXECUTION_DATA
    source = {"video_url": "fixtures/demo.mp4"}
    if any(field.get("name") == "source_file" and field.get("type") == "file"
           for field in declaration.get("create_spec", [])):
        schema = FILE_SOURCE_EXECUTION_DATA
        source = {"video_url": "",
                  "source_file": {"owner": "web", "virtual_path": "uploads/demo.mp4"}}
    return contract(f"执行管线 {name}，返回本次运行的终态、错误和产物。",
                    "Durable", schema, EXECUTION_RESULT,
                    {**JOB_EXAMPLE, "attempt": 1,
                     "row": {**JOB_EXAMPLE, "task_type": name, **source},
                     "params": declaration.get("defaults", {})},
                    {**JOB_EXAMPLE, "attempt": 1, "execution_id": "fixture-execution",
                     "outcome": "succeeded", "error": "", "result": {}})


CONTRACTS = {
    "ping": contract("读取管线域就绪状态与当前可执行管线。", "Ephemeral", EMPTY,
        obj({"ready": BOOL, "domain": {"const": "pipelines"}, "concurrency": {"const": 1},
             "owner_epoch": NULL_TEXT, "revision": COUNT, "pipeline_count": COUNT, "available_pipelines": STRINGS}),
        {}, {"ready": True, "domain": "pipelines", "concurrency": 1, "owner_epoch": "1",
             "revision": 1, "pipeline_count": 0, "available_pipelines": []}),
    "describe": contract("读取完整的管线与引擎需求声明快照。", "Ephemeral", EMPTY,
        obj({"owner_epoch": NULL_TEXT, "revision": COUNT, "pipelines": array(PIPELINE),
             "engine_requirements": REQUIREMENTS}),
        {}, {"owner_epoch": "1", "revision": 1, "pipelines": [],
             "engine_requirements": {"engines": [], "pipelines": {}}}),
    "consumer_ready": contract("向请求消费域重放当前完整管线声明。", "Durable",
        obj({"consumer_epoch": EPOCH}), ANNOUNCEMENT,
        {"consumer_epoch": "1"}, {"accepted": True, "pipeline_count": 0}),
    "engine_capability_snapshot": contract("接收引擎能力快照并刷新可运行管线。", "Durable",
        obj({"owner_epoch": EPOCH, "revision": POSITIVE,
             "capabilities": obj({"translation_target_languages": {**STRINGS, "uniqueItems": True}},
                                 open_record=True)}),
        obj({"accepted": {"const": True}, "unchanged": BOOL}),
        {"owner_epoch": "1", "revision": 1, "capabilities": {"translation_target_languages": ["zh"]}},
        {"accepted": True, "unchanged": False}),
    "inspect": contract("查询排队和运行的管线，或按任务读取执行记录及检查点。", "Ephemeral",
        {"oneOf": [
            obj({"view": {"const": "executions"}, "job_id": NULL_TEXT}, []),
            obj({"view": {"enum": ["job", "checkpoints", "runs"]}, **JOB, "step_name": NULL_TEXT},
                ["view", "job_id"]),
        ]},
        {"oneOf": [obj({"executions": array(JOB_VIEW)}),
                   obj({"runs": array(JOB_RUN), "checkpoints": array(CHECKPOINT)}),
                   obj({"runs": array(JOB_RUN)}), obj({"checkpoints": array(CHECKPOINT)})]},
        {"view": "job", **JOB_EXAMPLE}, {"runs": [], "checkpoints": []}),
    "cancel": contract("请求取消指定任务的管线及正在等待的引擎调用。", "Durable",
        obj(JOB), obj({"cancel_requested": BOOL}), JOB_EXAMPLE, {"cancel_requested": False}),
    "validate": contract("用指定管线的参数规则规范化任务参数。", "Ephemeral",
        obj({"pipeline": ID, "params": {"type": ["object", "null"]}}, ["pipeline"]),
        obj({"params": MAP}), {"pipeline": "fixture", "params": {}}, {"params": {}}),
    "cleanup": contract("在删除或成功确认后清理指定任务的检查点。", "Durable",
        {"oneOf": [
            obj({**JOB, "reason": {"const": "deleted"}, "attempt": POSITIVE, "task_type": TEXT,
                 "execution_id": NULL_TEXT}, ["job_id", "reason"]),
            obj({**JOB, "reason": {"const": "succeeded"}, "attempt": POSITIVE, "execution_id": ID},
                ["job_id", "reason", "execution_id"]),
        ]},
        obj({"deleted_checkpoints": COUNT, "stale": BOOL}, ["deleted_checkpoints"]),
        {**JOB_EXAMPLE, "reason": "deleted"}, {"deleted_checkpoints": 0}),
}
