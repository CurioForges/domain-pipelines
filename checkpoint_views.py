"""Owner-generated checkpoint summaries; callers need not interpret stored schema."""
import json
import base64
from pathlib import Path
from .framework.checkpoint import query_rows, SCHEMA_VERSION
from .framework.fingerprint import unpack

PREVIEW_BYTES = 256 * 1024


def json_type(value):
    if value is None:
        return 'null'
    if isinstance(value, bool):
        return 'boolean'
    if isinstance(value, (str, Path, bytes)):
        return 'string'
    if isinstance(value, (int, float)):
        return 'number'
    if isinstance(value, (list, tuple)):
        return 'array'
    return 'object'


def summary(record_id, job_id, step, *, preview=False):
    encoded = step.get('outputs')
    outputs = unpack(encoded) if step.get('_modern') else encoded
    detail = {'type': json_type(outputs)}
    if isinstance(outputs, dict):
        detail.update(field_count=len(outputs), fields=[{'name': key, 'type': json_type(value)}
                                                       for key, value in list(outputs.items())[:100]])
        if len(outputs) > 100:
            detail['omitted_field_count'] = len(outputs) - 100
    result = {'record_id': record_id, 'job_id': job_id, 'step_name': step.get('step_name'),
              'created_at': step.get('completed_at', step.get('created_at')),
              'artifacts': step.get('artifacts', []), 'output_summary': detail, 'outputs_omitted': True}
    if preview:
        def default(value):
            if isinstance(value, Path):
                return str(value)
            if isinstance(value, bytes):
                return base64.b64encode(value).decode('ascii')
            raise TypeError(f'不能预览的值类型: {type(value).__name__}')
        encoder = json.JSONEncoder(ensure_ascii=False, allow_nan=False, separators=(',', ':'), default=default)
        content, total = bytearray(), 0
        for chunk in encoder.iterencode(outputs):
            raw = chunk.encode('utf-8')
            total += len(raw)
            content.extend(raw[:max(0, PREVIEW_BYTES - len(content))])
        result.update(output_preview=content.decode('utf-8', errors='ignore'),
                      truncated=total > PREVIEW_BYTES, original_bytes=total)
    return result


async def checkpoint_summaries(sdk, job_id, step_name=None):
    result = []
    for row in await query_rows(sdk, job_id):
        data = row['data']
        steps = data['steps'] if data.get('schema_version') == SCHEMA_VERSION else [data]
        for step in steps:
            if step_name is not None and step.get('step_name') != step_name:
                continue
            item = dict(step)
            item['_modern'] = data.get('schema_version') == SCHEMA_VERSION
            result.append(summary(row['record_id'], job_id, item, preview=step_name is not None))
    if step_name and result:
        return [max(result, key=lambda value: value['created_at'] or 0)]
    return result
