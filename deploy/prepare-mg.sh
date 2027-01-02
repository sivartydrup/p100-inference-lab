#!/bin/bash
# Run as the inference user after cloning the pinned upstream revision.
# Builds engine-mg (rebuilding when the pinned commit or readiness patch
# changes) and its llama.cpp CPU tokenizer and picture helpers, downloads
# Meta's Muse Glimmer 1.5 GGUF and picture projector, and writes the private
# profile.
set -euo pipefail
deploy_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
release="$HOME/inference/scream-mg"
data="$HOME/inference/scream-mg-1m"
models="$data/models"
llama="$release/llama.cpp"
export PATH="/usr/local/cuda-12.8/bin:$PATH"
export CUDA=/usr/local/cuda-12.8

cd "$release"
test "$(git rev-parse HEAD)" = 60811b04590bacb99dd10db60dc3b09c86c4d71e
if ! git apply --reverse --check "$deploy_dir/scream-mg-ready.patch" 2>/dev/null; then
    git apply "$deploy_dir/scream-mg-ready.patch"
fi
build_id="$(git rev-parse HEAD)-$(sha256sum "$deploy_dir/scream-mg-ready.patch" | cut -c1-16)"
stamp="$release/.mg-build-id"
if [ ! -x engine-mg/mg ] || [ "$(cat "$stamp" 2>/dev/null || true)" != "$build_id" ]; then
    bash engine-mg/build.sh
    printf '%s\n' "$build_id" > "$stamp"
fi

if [ ! -d "$llama/.git" ]; then
    git clone --filter=blob:none https://github.com/ggml-org/llama.cpp.git "$llama"
fi
if [ "$(git -C "$llama" rev-parse HEAD 2>/dev/null || true)" != 7e99755453eb8bde3054c969bc737ae8c5433268 ]; then
    git -C "$llama" fetch --depth 1 origin 7e99755453eb8bde3054c969bc737ae8c5433268
    git -C "$llama" checkout --detach 7e99755453eb8bde3054c969bc737ae8c5433268
fi
cmake -S "$llama" -B "$llama/build-cpu" -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=ON \
    -DGGML_CUDA=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_BUILD_SERVER=OFF \
    -DLLAMA_BUILD_TOOLS=ON -DLLAMA_BUILD_COMMON=ON -DCMAKE_CXX_COMPILER=g++-13 -DCMAKE_C_COMPILER=gcc-13
cmake --build "$llama/build-cpu" -j "${JOBS:-8}" --target llama ggml-base ggml-cpu ggml mtmd
g++ -O2 -std=c++17 -I"$llama/include" -I"$llama/ggml/include" -o engine-mg/serve/m5n_tok \
    engine-m5n/serve/m5n_tok.cpp -L"$llama/build-cpu/bin" -lllama -Wl,-rpath,"$llama/build-cpu/bin"
ln -sfn build-cpu "$llama/build"
MG_VIS_LLAMA="$llama" bash engine-mg/serve/build_mg_vis.sh

umask 077
mkdir -p "$models" "$data/logs"
if [ ! -x "$data/venv/bin/python" ]; then
    python3 -m venv "$data/venv"
fi
"$data/venv/bin/pip" install --quiet jinja2 numpy
"$data/venv/bin/pip" install --quiet -e "$llama/gguf-py"

base="https://huggingface.co/meta-models/Muse-Glimmer-1.5-30B-GGUF/resolve/main"
fetch() {
    local remote="$1" name="$2" size="$3" digest="$4"
    local path="$models/$name"
    if [ -f "$path" ] && [ "$(stat -c %s "$path")" = "$size" ] &&
       printf '%s  %s\n' "$digest" "$path" | sha256sum -c --status -; then
        echo "already verified $name"
        return
    fi
    echo "downloading $name ($size bytes)"
    local try
    for try in 1 2 3 4 5 6 7 8 9 10; do
        curl -fL --retry 5 --retry-delay 5 -C - -o "$path.part" "$base/$remote" && break
        sleep 5
    done
    mv "$path.part" "$path"
    printf '%s  %s\n' "$digest" "$path" | sha256sum -c -
}
fetch "Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf" "Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf" \
    15686273440 ded20b3bb3e98b9872a53e6e4c59b4b2e4c77d793c9559ac5c534d415addeb91
fetch "mmproj-Muse-Glimmer-1.5-30B-INT4.gguf" "mmproj-Muse-Glimmer-1.5-30B-INT4.gguf" \
    1664293760 7b7ccaf0d05732d42c6c41add16616086cffdf426c7c55b9460db82429da2827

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
release = Path.home() / 'inference/scream-mg'
alias = 'scream-mg-muse-glimmer-1.5-30b-1m'
key = (data / 'inference-key').read_text().strip()
assert len(key) >= 32
model = data / 'models' / 'Muse-Glimmer-1.5-30B-INT4-Q4_K.gguf'
mmproj = data / 'models' / 'mmproj-Muse-Glimmer-1.5-30B-INT4.gguf'
assert model.is_file() and mmproj.is_file()
profile = {
    'family': 'mg',
    'model_name': alias,
    'alias': alias,
    'port': 8094,
    'api_key': key,
    'context': 1048576,
    'max_output': 32768,
    'exe': str(release / 'engine-mg' / 'mg'),
    'tok': str(release / 'engine-mg' / 'serve' / 'm5n_tok'),
    'run': str(release / 'engine-mg' / 'serve' / 'run_server.sh'),
    'python': str(data / 'venv' / 'bin' / 'python'),
    'model': str(model),
    'mmproj': str(mmproj),
    'args': ['--model', str(model), '--alias', alias, '--host', '127.0.0.1', '--port', '8094',
             '-c', '1048576', '--mmproj', str(mmproj)],
}
path = data / 'profile.json'
path.write_text(json.dumps(profile, indent=2) + '\n')
path.chmod(0o600)
print('mg profile configured for ' + alias + ' on port 8094')
PY
