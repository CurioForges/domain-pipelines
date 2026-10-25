#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
# Synchronize the project's single base environment in place.
env_dir="${1:-.venv}"
if [ "$env_dir" != '.venv' ] || [ -L "$env_dir" ]; then
  echo '基础环境固定为项目 .venv，不创建其他共享环境。' >&2; exit 2
fi
# Stop domains using .venv before changing installed packages.
uv run --no-project --no-config --python 3.11 python - "$PWD/$env_dir" <<'PY'
from pathlib import Path
import sys
candidate=Path(sys.argv[1]).absolute()
for entry in Path('/proc').iterdir():
    if not entry.name.isdigit(): continue
    try:
        cmd=(entry/'cmdline').read_bytes().split(b'\0')
        if not cmd or not cmd[0]: continue
        exe=Path(cmd[0].decode())
        if not exe.is_absolute(): exe=(entry/'cwd').resolve()/exe
        if exe.parent.absolute()==candidate/'bin':
            raise SystemExit(f'环境正被 PID {entry.name} 使用；请先停止使用 .venv 的域。')
    except (OSError, UnicodeError): continue
PY
if [ ! -x "$env_dir/bin/python" ]; then uv venv --no-project --python 3.11 "$env_dir"; fi
uv pip sync --python "$env_dir/bin/python" \
  --index http://debian.lan:3257/api/packages/Carnation/pypi/simple/ \
  --index https://pypi.org/simple --index-strategy unsafe-best-match \
  requirements-base.txt
uv pip check --python "$env_dir/bin/python"
printf '基础环境已准备：%s\n未修改 kernel_boot.json；请启动内核并检查域状态。\n' "$env_dir"
