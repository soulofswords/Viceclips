"""Optional GPU fast path for local Ollama GGUF models on Windows."""
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import time

import requests


def generate(model, prompt):
    lib = Path(os.environ["LOCALAPPDATA"]) / "Programs/Ollama/lib/ollama"
    exe = lib / "llama-server.exe"
    cuda = next(d for d in sorted(lib.glob("cuda_v*"), reverse=True) if (d / "ggml-cuda.dll").exists())
    root = Path(os.getenv("OLLAMA_MODELS") or Path.home() / ".ollama/models")
    name, _, tag = model.partition(":")
    manifest = root / "manifests/registry.ollama.ai/library" / name / (tag or "latest")
    layer = next(x for x in json.loads(manifest.read_bytes())["layers"] if x["mediaType"].endswith(".model"))
    blob = root / "blobs" / layer["digest"].replace(":", "-")
    env = dict(os.environ, GGML_BACKEND_PATH=str(cuda / "ggml-cuda.dll"),
               PATH=os.pathsep.join([str(cuda), str(lib), os.environ["PATH"]]))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    token = secrets.token_hex(24)
    base = f"http://127.0.0.1:{port}"
    args = [str(exe), "--offline", "--no-webui", "--host", "127.0.0.1", "--port", str(port),
            "--api-key", token, "-m", str(blob), "-ngl", "99", "--device", "CUDA0",
            "-c", "8192", "-np", "1", "--reasoning", "off"]
    with requests.Session() as session:
        session.trust_env = False
        session.headers["Authorization"] = "Bearer " + token
        proc = subprocess.Popen(args, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                                creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            for _ in range(250):
                if proc.poll() is not None:
                    raise RuntimeError("GPU runner failed to load")
                try:
                    if session.get(base + "/health", timeout=1).ok:
                        break
                except requests.RequestException:
                    pass
                time.sleep(.2)
            else:
                raise TimeoutError("GPU runner startup")
            fields = {"start": {"type": "number"}, "end": {"type": "number"},
                      "hook_text": {"type": "string"}, "viral_score": {"type": "integer"}}
            schema = {"type": "object", "properties": {"clips": {"type": "array",
                      "minItems": 1, "maxItems": 3, "items": {"type": "object",
                      "properties": fields, "required": list(fields), "additionalProperties": False}}},
                      "required": ["clips"], "additionalProperties": False}
            resp = session.post(base + "/completion", timeout=60, json={
                "prompt": "<|im_start|>user\n" + prompt + "\n/no_think<|im_end|>\n<|im_start|>assistant\n<think>\n\n</think>\n\n",
                "json_schema": schema, "temperature": .1, "n_predict": 650})
            resp.raise_for_status()
            return resp.json()["content"]
        finally:
            if proc.poll() is None:
                proc.terminate()
                proc.wait(timeout=10)
