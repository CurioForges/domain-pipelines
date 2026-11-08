"""管线侧的文件对象路径（C4）。

业务只处理逻辑路径：``VPath('jobs/<job>/separation/audio.wav')``。
- VPath 的 ``as_ref()`` 固定 owner=pipelines，只适用于**本域自己创建**的对象；
- 引擎产出物的归属域是引擎（``put`` 在调用域命名空间创建），必须使用引擎返回的文件对象，
  不要拿本域 VPath 去 ``get``（``(owner, virtual_path)`` 才是对象身份，见宪法 C4）；
- 传给引擎：``EngineValues`` 自动编码成 ``{owner, virtual_path}``；
- 本地读写：``open(vpath)`` 走 SDK 的 ``vfs://`` 拦截（写走暂存区，close 时 put）；
- 需要原生路径的库（soundfile/librosa/ffmpeg）：``ctx.native(vpath)`` 解析成物理文件。
"""
from __future__ import annotations

import builtins
from pathlib import Path


OWNER = 'pipelines'


class VPath:
    """逻辑路径值对象；不做内核 IO，内核查询由 RunContext 负责。"""

    __slots__ = ('virtual_path',)

    def __init__(self, virtual_path: str) -> None:
        self.virtual_path = str(virtual_path).strip('/')

    # ── 路径运算 ──────────────────────────────────────────────────────────
    def __truediv__(self, name: str) -> 'VPath':
        return VPath(f'{self.virtual_path}/{str(name).strip("/")}')

    def __str__(self) -> str:
        return self.virtual_path

    def __repr__(self) -> str:
        return f'VPath({self.virtual_path!r})'

    def __eq__(self, other) -> bool:
        if isinstance(other, VPath):
            return self.virtual_path == other.virtual_path
        if isinstance(other, str):
            return self.virtual_path == other.strip('/')
        return NotImplemented

    def __hash__(self) -> int:
        return hash(self.virtual_path)

    @property
    def name(self) -> str:
        return self.virtual_path.rsplit('/', 1)[-1]

    @property
    def stem(self) -> str:
        name = self.name
        return name.rsplit('.', 1)[0] if '.' in name else name

    @property
    def suffix(self) -> str:
        name = self.name
        return ('.' + name.rsplit('.', 1)[1]) if '.' in name else ''

    @property
    def suffixes(self) -> list[str]:
        name = self.name
        return ['.' + part for part in name.split('.')[1:]] if '.' in name else []

    @property
    def parent(self) -> 'VPath':
        return VPath(self.virtual_path.rsplit('/', 1)[0] if '/' in self.virtual_path else '')

    def with_suffix(self, suffix: str) -> 'VPath':
        parent = self.parent
        stem = self.stem
        return (parent / (stem + suffix)) if parent.virtual_path else VPath(stem + suffix)

    # ── 文件对象 ──────────────────────────────────────────────────────────
    def as_ref(self) -> dict[str, str]:
        return {'owner': OWNER, 'virtual_path': self.virtual_path}

    def open(self, mode: str = 'rb', **kwargs):
        """``open(vpath)``：读写都走 SDK 的 vfs 拦截。"""
        return builtins.open(f'vfs://{self.virtual_path}', mode, **kwargs)

    def read_text(self, encoding: str = 'utf-8') -> str:
        with builtins.open(f'vfs://{self.virtual_path}', 'r', encoding=encoding) as handle:
            return handle.read()

    def write_text(self, text: str, encoding: str = 'utf-8') -> int:
        with builtins.open(f'vfs://{self.virtual_path}', 'w', encoding=encoding) as handle:
            return handle.write(text)

    def read_bytes(self) -> bytes:
        with builtins.open(f'vfs://{self.virtual_path}', 'rb') as handle:
            return handle.read()

    def write_bytes(self, data: bytes) -> int:
        with builtins.open(f'vfs://{self.virtual_path}', 'wb') as handle:
            return handle.write(data)


def is_ref(value) -> bool:
    return isinstance(value, dict) and isinstance(value.get('owner'), str) and isinstance(value.get('virtual_path'), str)


def to_vpath(value) -> VPath:
    """接受 VPath / 文件对象引用 / ``vfs://`` 或裸逻辑路径。"""
    if isinstance(value, VPath):
        return value
    if is_ref(value):
        return VPath(value['virtual_path'])
    text = str(value)
    if text.startswith('vfs://'):
        text = text[len('vfs://'):]
    return VPath(text)


def to_path(meta: dict) -> Path:
    """文件对象元数据 → 物理路径（本地库/ffmpeg 用）。"""
    return Path(meta['physical_path'])


class VfsOps:
    """把逻辑路径的本地读写包装成可注入的回调（渲染单元用，不碰内核细节）。"""

    def __init__(self, ctx) -> None:
        self._ctx = ctx

    def native(self, value):
        return self._ctx.native(value)

    def exists(self, value):
        from pathlib import Path
        if isinstance(value, (str, Path)) and not str(value).startswith('vfs://'):
            candidate = Path(str(value))
            if candidate.is_absolute() and candidate.exists():
                return True
        return self._ctx.exists(value)

    def unlink(self, value):
        return self._ctx.unlink(value)

    def read_wav(self, value):
        import soundfile as sf
        return sf.read(str(self._ctx.native(value)), dtype="float32", always_2d=True)[0]

    def write_wav(self, value, data, sr):
        import io
        import soundfile as sf
        buffer = io.BytesIO()
        sf.write(buffer, data, int(sr), format="WAV")
        self._ctx.path(value).write_bytes(buffer.getvalue())

    def info(self, value):
        import soundfile as sf
        return sf.info(str(self._ctx.native(value)))
