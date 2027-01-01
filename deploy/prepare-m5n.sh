#!/bin/bash
# Run as the inference user after cloning the pinned upstream revision.
# Applies the lab's engine patches, builds engine-m5n and its llama.cpp helper
# tools, downloads the unsloth UD-Q8_K_XL shards and mmproj-F16, and writes the
# private profile.
set -euo pipefail
deploy_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
release="$HOME/inference/scream-m5n"
data="$HOME/inference/scream-m5n-256k"
models="$data/models"
llama="$release/llama.cpp"
export PATH="/usr/local/cuda-12.8/bin:$PATH"
export CUDA=/usr/local/cuda-12.8

cd "$release"
command -v ffmpeg >/dev/null && command -v ffprobe >/dev/null || {
    echo "ffmpeg and ffprobe are required in PATH (install the ffmpeg package) for WebP images" >&2
    exit 1
}
test "$(git rev-parse HEAD)" = 4a598d5dc6ad301580410004aec8bd713bc29b39
for patch in scream-m5n-unsloth.patch scream-m5n-local.patch scream-m5n-avx2.patch; do
    if ! git apply --reverse --check "$deploy_dir/$patch" 2>/dev/null; then
        git apply "$deploy_dir/$patch"
    fi
done
build_id="$(git rev-parse HEAD)-$(cat "$deploy_dir/scream-m5n-unsloth.patch" "$deploy_dir/scream-m5n-local.patch" "$deploy_dir/scream-m5n-avx2.patch" | sha256sum | cut -c1-16)"
stamp="$release/.m5n-build-id"
if [ ! -x engine-m5n/m5n ] || [ "$(cat "$stamp" 2>/dev/null || true)" != "$build_id" ]; then
    # the lab host has no AVX-512; the upstream default stays AVX-512 and AVX2 is opt-in
    AVX2=1 bash engine-m5n/build.sh
    printf '%s\n' "$build_id" > "$stamp"
fi

if [ ! -d "$llama/.git" ]; then
    git clone --filter=blob:none https://github.com/ggml-org/llama.cpp.git "$llama"
fi
if [ "$(git -C "$llama" rev-parse HEAD 2>/dev/null || true)" != b8cf501a3b19f7c474770e1af8dc87d58af4f9de ]; then
    git -C "$llama" fetch --depth 1 origin b8cf501a3b19f7c474770e1af8dc87d58af4f9de
    git -C "$llama" checkout --detach b8cf501a3b19f7c474770e1af8dc87d58af4f9de
fi
if [ ! -f "$llama/build-cpu/bin/libmtmd.so" ]; then
    cmake -S "$llama" -B "$llama/build-cpu" -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=ON \
        -DGGML_CUDA=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF -DLLAMA_BUILD_SERVER=OFF \
        -DLLAMA_BUILD_TOOLS=ON -DLLAMA_BUILD_COMMON=ON -DCMAKE_CXX_COMPILER=g++-13 -DCMAKE_C_COMPILER=gcc-13
    cmake --build "$llama/build-cpu" -j "${JOBS:-8}" --target llama ggml-base ggml-cpu ggml mtmd
fi
g++ -O2 -std=c++17 -pthread -I"$llama/include" -I"$llama/ggml/include" -o engine-m5n/serve/m5n_tok \
    engine-m5n/serve/m5n_tok.cpp -L"$llama/build-cpu/bin" -lllama -Wl,-rpath,"$llama/build-cpu/bin"
g++ -O2 -std=c++17 -I"$llama/include" -I"$llama/ggml/include" -I"$llama/tools/mtmd" -o engine-m5n/serve/m5n_vis \
    engine-m5n/serve/m5n_vis.cpp -L"$llama/build-cpu/bin" -lmtmd -lllama -lggml -lggml-base \
    -Wl,-rpath,"$llama/build-cpu/bin"
g++ -O2 -std=c++17 -I"$llama/include" -I"$llama/ggml/include" -o engine-m5n/ref/ref_dump \
    engine-m5n/ref/ref_dump.cpp -L"$llama/build-cpu/bin" -lllama -lggml -lggml-base \
    -Wl,-rpath,"$llama/build-cpu/bin"

umask 077
mkdir -p "$models" "$data/logs"
if [ ! -x "$data/venv/bin/python" ]; then
    python3 -m venv "$data/venv"
fi
"$data/venv/bin/pip" install --quiet jinja2 numpy
"$data/venv/bin/pip" install --quiet -e "$llama/gguf-py"

base="https://huggingface.co/unsloth/NemoChonk-Nano-95B-A7B-Preview-GGUF/resolve/main"
fetch() {
    local remote="$1" name="$2" size="$3" digest="$4" url="${5:-$base/$1}"
    local path="$models/$name"
    if [ -f "$path" ] && [ "$(stat -c %s "$path")" = "$size" ] &&
       printf '%s  %s\n' "$digest" "$path" | sha256sum -c --status -; then
        echo "already verified $name"
        return
    fi
    echo "downloading $name ($size bytes)"
    local try
    for try in 1 2 3 4 5 6 7 8 9 10; do
        curl -fL --retry 5 --retry-delay 5 -C - -o "$path.part" "$url" && break
        sleep 5
    done
    mv "$path.part" "$path"
    printf '%s  %s\n' "$digest" "$path" | sha256sum -c -
}
fetch "UD-Q8_K_XL/NemoChonk-Nano-95B-A7B-Preview-UD-Q8_K_XL-00001-of-00002.gguf" \
    "NemoChonk-Nano-95B-A7B-Preview-UD-Q8_K_XL-00001-of-00002.gguf" 49963182176 \
    6ec65a7884ab65aa334d30bdfd8f918a779ee9d35745221f1950abf883701392
fetch "UD-Q8_K_XL/NemoChonk-Nano-95B-A7B-Preview-UD-Q8_K_XL-00002-of-00002.gguf" \
    "NemoChonk-Nano-95B-A7B-Preview-UD-Q8_K_XL-00002-of-00002.gguf" 8061577568 \
    9186494fce5b6b12c1dd8a3dfc8ce05d28cc10bd8b6d5e82c95be21d1b286c26
fetch "mmproj-F16.gguf" "mmproj-F16.gguf" 3339516384 \
    35d858593cc3a0e5a235e830a02a1aa01956e7f9ffc515475902eef2ae8776c0
# The MTP draft head: ggml-org ships it as its own file, the Unsloth upload has none. The engine reads it beside the model
# as mtp-<model file name>.gguf (mtp_beside in m5n.cu); the lab's run_server.sh defaults M5N_MTP=1.
fetch "mtp-NemoChonk-Nano-95B-A7B-Preview-MXFP4.gguf" "mtp-NemoChonk-Nano-95B-A7B-Preview-MXFP4.gguf" 3530462432 \
    36ce093d088dd22895b633231b15a126de621ebe18b4b9d68d5d222734b51b19 \
    "https://huggingface.co/ggml-org/NemoChonk-Nano-95B-A7B-Preview-GGUF/resolve/main/mtp-NemoChonk-Nano-95B-A7B-Preview-MXFP4.gguf"
ln -sfn "mtp-NemoChonk-Nano-95B-A7B-Preview-MXFP4.gguf" \
    "$models/mtp-NemoChonk-Nano-95B-A7B-Preview-UD-Q8_K_XL-00001-of-00002.gguf"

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
release = Path.home() / 'inference/scream-m5n'
alias = 'scream-m5n-nemochonk-nano-95b-a7b-1m'
key = (data / 'inference-key').read_text().strip()
assert len(key) >= 32
model = data / 'models' / 'NemoChonk-Nano-95B-A7B-Preview-UD-Q8_K_XL-00001-of-00002.gguf'
assert model.is_file()
mmproj = data / 'models' / 'mmproj-F16.gguf'
assert mmproj.is_file()
profile = {
    'family': 'm5n',
    'model_name': alias,
    'alias': alias,
    'port': 8093,
    'api_key': key,
    'context': 1048576,
    'max_output': 32768,
    'exe': str(release / 'engine-m5n' / 'm5n'),
    'tok': str(release / 'engine-m5n' / 'serve' / 'm5n_tok'),
    'vis': str(release / 'engine-m5n' / 'serve' / 'm5n_vis'),
    'run': str(release / 'engine-m5n' / 'serve' / 'run_server.sh'),
    'python': str(data / 'venv' / 'bin' / 'python'),
    'model': str(model),
    'mmproj': str(mmproj),
    'args': ['--model', str(model), '--alias', alias, '--host', '127.0.0.1', '--port', '8093',
             '-c', '1048576', '--mmproj', str(mmproj)],
    'vision': {'exe': str(release / 'engine-m5n' / 'serve' / 'm5n_vis'),
               'mmproj': str(mmproj), 'model': str(model)},
}
path = data / 'profile.json'
path.write_text(json.dumps(profile, indent=2) + '\n')
path.chmod(0o600)
print('m5n profile configured for ' + alias + ' on port 8093')
PY
