"""管线本地值与 Engines C4 消息之间的编解码。"""
from uuid import uuid4

from .vfs import VPath


class EngineValues:
    def __init__(self, sdk, job_id):
        self.sdk = sdk
        self.job_id = job_id

    def encode(self, value):
        import numpy as np

        if isinstance(value, VPath):
            return value.as_ref()
        if isinstance(value, np.ndarray):
            path = VPath(f'jobs/{self.job_id}/engine_data/{uuid4().hex}.npy')
            with path.open('wb') as handle:
                np.save(handle, value, allow_pickle=False)
            return {
                '$engine_data': 'numpy', 'version': 1, **path.as_ref(),
                'dtype': str(value.dtype), 'shape': list(value.shape),
            }
        if isinstance(value, np.generic):
            return value.item()
        if isinstance(value, dict):
            return {key: self.encode(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.encode(item) for item in value]
        return value

    async def decode(self, value):
        if isinstance(value, list):
            return [await self.decode(item) for item in value]
        if not isinstance(value, dict):
            return value
        kind = value.get('$engine_data')
        if kind is None:
            return {key: await self.decode(item) for key, item in value.items()}
        # Tensor payloads can be forwarded as C4 references without loading Torch.
        if kind not in ('numpy', 'image'):
            return value
        meta = await self.sdk.get_object(value['virtual_path'], value['owner'])
        if kind == 'numpy':
            import numpy as np

            return np.load(meta['physical_path'], allow_pickle=False)
        from PIL import Image

        with Image.open(meta['physical_path']) as image:
            return image.copy()
