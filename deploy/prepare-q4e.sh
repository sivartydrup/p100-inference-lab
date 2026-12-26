#!/bin/bash
# Run as the inference user after cloning the pinned upstream revision.
# Prepares a separate Q4E profile; the existing Qwen4 strata-split-2 files are not modified.
set -euo pipefail
release="$HOME/inference/scream-q4e"
data="$HOME/inference/scream-q4e-768k"
shared="$HOME/inference/scream-qwen4-768k/models"
export CUDA=/usr/local/cuda-12.8
cd "$release"
test "$(git rev-parse HEAD)" = 64a73effbb591b9bc377aa2cecffa836487b4b7d
if [ ! -x engine-q4e/build/q4e ]; then
    bash engine-q4e/build.sh
fi
umask 077
mkdir -p "$data/models" "$data/logs"
q4="Qwen4-35B-A3B-UD-Q4_K_XL-00002-of-00002.gguf"
if [ ! -e "$data/models/$q4" ]; then
    ln "$shared/$q4" "$data/models/$q4"
fi
if [ ! -e "$data/models/mmproj-F16.gguf" ]; then
    ln "$shared/mmproj-F16.gguf" "$data/models/mmproj-F16.gguf"
fi
# UD-Q3_K_XL: the upstream-supported 16 GB / long-context recipe. The requested
# ISTA-DASLab GSQ-RCO IQ3_XXS file uses expert types q4e has no kernels for.
bash setup.sh "$data" --model qwen4_35b --engine q4e --quant q3_k_xl --gpu 0,1
key="$data/inference-key"
if [ ! -f "$key" ]; then
    python3 -c 'import secrets; print(secrets.token_urlsafe(48))' > "$key"
fi
chmod 600 "$key"
python3 - "$data" <<'PY'
import json
from pathlib import Path
import sys

data = Path(sys.argv[1])
key = (data / 'inference-key').read_text().strip()
assert len(key) >= 32
for name in ('profile.json', 'profile-one.json'):
    path = data / name
    if not path.exists():
        continue
    profile = json.loads(path.read_text())
    assert profile['family'] == 'qwen4'
    assert profile['args'][profile['args'].index('--max-context') + 1] == '786432'
    assert profile['exe'] == '/home/trav/inference/scream-q4e/engine-q4e/build/q4e'
    assert Path(profile['tokenizer']).is_dir()
    assert Path(profile['vision']['exe']).is_file()
    assert Path(profile['vision']['mmproj']).is_file()
    profile.update(model_name='scream-q4e-qwen4-35b-a3b-768k', port=8092, api_key=key)
    path.write_text(json.dumps(profile, indent=2) + '\n')
    path.chmod(0o600)
print('q4e profile configured for scream-q4e-qwen4-35b-a3b-768k on port 8092')
PY
