#!/bin/bash
# Run as the inference user after cloning the pinned upstream revision.
# Prepares the 768K Q4E profile using Unsloth's UD-Q4_K_XL (the upstream default)
# with the 1 January 2027 writing settings. Upgrading moves pre-1 January
# profile.json/profile-one.json into a private backup and regenerates both.
# The requested ISTA-DASLab GSQ-RCO IQ3_XXS file still mixes IQ1/IQ2 expert types
# q4e does not support; UD-Q2_K_XL's IQ3_XXS gate/up experts are supported.
set -euo pipefail
release="$HOME/inference/scream-q4e"
data="$HOME/inference/scream-q4e-768k"
export CUDA=/usr/local/cuda-12.8
cd "$release"
test "$(git rev-parse HEAD)" = 60811b04590bacb99dd10db60dc3b09c86c4d71e
build_id="$(git rev-parse HEAD)"
stamp="$release/.q4e-build-id"
if [ ! -x engine-q4e/build/q4e ] || [ ! -x engine-q4e/build/q4e_vis ] ||
   [ "$(cat "$stamp" 2>/dev/null || true)" != "$build_id" ]; then
    bash engine-q4e/build.sh
    printf '%s\n' "$build_id" > "$stamp"
fi
umask 077
mkdir -p "$data/models" "$data/logs"
old_profiles=0
for name in profile.json profile-one.json; do
    if [ -f "$data/$name" ] && ! grep -qs '"a3f"' "$data/$name"; then
        old_profiles=1
    fi
done
if [ "$old_profiles" = 1 ]; then
    backup=$(mktemp -d "$data/profile-backup-$(date -u +%Y%m%dT%H%M%SZ).XXXXXX")
    for name in profile.json profile-one.json; do
        if [ -f "$data/$name" ]; then
            mv "$data/$name" "$backup/$name"
        fi
    done
    echo "q4e old profiles backed up to $backup"
fi
bash setup.sh "$data" --model qwen4_35b --engine q4e --quant q4_k_xl --gpu 0,1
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
    assert profile['args'][profile['args'].index('--lookup') + 1] == '4'
    assert profile.get('auto_pin') is True
    assert 'a3f' in profile['env']['Q4E_ON']
    assert profile['exe'] == '/home/trav/inference/scream-q4e/engine-q4e/build/q4e'
    assert Path(profile['tokenizer']).is_dir()
    assert Path(profile['vision']['exe']).is_file()
    assert Path(profile['vision']['mmproj']).is_file()
    profile.update(model_name='scream-q4e-qwen4-35b-a3b-768k', port=8092, api_key=key)
    path.write_text(json.dumps(profile, indent=2) + '\n')
    path.chmod(0o600)
print('q4e profile configured for scream-q4e-qwen4-35b-a3b-768k on port 8092')
PY
