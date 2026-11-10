"""引擎消息的数组文件契约；只读引擎产物，只写本管线域产物。"""
import os
from pathlib import Path
from uuid import uuid4


class EngineValues:
    def __init__(self):
        root = Path(os.environ.get('ATELIER_ROOT') or Path.cwd()).resolve()
        data = root / 'data'
        self.inputs = (data / 'pipelines-artifacts').resolve()
        self.outputs = (data / 'engine-artifacts').resolve()

    def encode(self, value):
        import numpy as np
        from .vfs import VPath
        if isinstance(value, VPath):
            return value.as_ref()
        if isinstance(value, np.ndarray):
            self.inputs.mkdir(parents=True, exist_ok=True)
            path = self.inputs / (uuid4().hex + '.npy')
            np.save(path, value, allow_pickle=False)
            return {'$engine_data': 'numpy', 'version': 1, 'path': str(path)}
        if isinstance(value, np.generic):
            return value.item()
        if isinstance(value, Path):
            return str(value)
        if isinstance(value, dict):
            if '$engine_data' in value:
                raise ValueError('不能伪造引擎数据引用')
            return {key: self.encode(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.encode(item) for item in value]
        return value

    def decode(self, value):
        if isinstance(value, list):
            return [self.decode(item) for item in value]
        if not isinstance(value, dict):
            return value
        if '$engine_data' not in value:
            return {key: self.decode(item) for key, item in value.items()}
        path = Path(value['path']).resolve()
        if value.get('version') != 1 or not path.is_relative_to(self.outputs):
            raise ValueError('非法引擎产物引用')
        if value['$engine_data'] == 'numpy':
            import numpy as np
            return np.load(path, allow_pickle=False)
        if value['$engine_data'] == 'image':
            from PIL import Image
            with Image.open(path) as image:
                image.load()
                return image.copy()
        raise ValueError(f"管线不支持的引擎结果类型: {value['$engine_data']}")
