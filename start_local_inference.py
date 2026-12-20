"""Start local CPU inference dependencies on Windows for the Compose stack."""
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
from dotenv import dotenv_values


def start(port, cmd, **env):
    with socket.socket() as sock:
        sock.settimeout(1)
        if sock.connect_ex(("127.0.0.1", port)) == 0:
            print(port, "already listening")
            return
    log = Path(tempfile.gettempdir()) / f"cadence-inference-{port}.log"
    with log.open("ab") as out:
        process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out,
            stderr=subprocess.STDOUT, creationflags=subprocess.CREATE_NO_WINDOW,
            env={**os.environ, **env})
    print(port, "started", process.pid, log)


if __name__ == "__main__":
    os.chdir(Path(__file__).resolve().parent)
    settings = dotenv_values(".env")
    cache = os.getenv("HF_HUB_CACHE", "E:/CadenceModels/hub")
    host = ["--host", "127.0.0.1"]
    start(8092, [str(Path(sys.executable).with_name("Scripts") / "transformers.exe"),
          "serve", "Qwen/Qwen2.5-1.5B-Instruct", *host, "--port", "8092", "--default-seed", "42"],
          HF_HUB_CACHE=cache, CUDA_VISIBLE_DEVICES="-1", OMP_NUM_THREADS="5", HF_HUB_OFFLINE="1")
    start(8093, [sys.executable, "-m", "uvicorn", "rerank_service:app", *host, "--port", "8093"],
          CADENCE_RAG_SECRET=settings["CADENCE_RAG_SECRET"], HF_HUB_OFFLINE="1")
    start(4000, [".venv-gateway/Scripts/litellm.exe", "--config", "litellm.local.yaml",
          *host, "--port", "4000"], CADENCE_LITELLM_API_KEY=settings["CADENCE_LITELLM_API_KEY"],
          LITELLM_LOCAL_MODEL_COST_MAP="True")
