"""集成测试夹具：在本地真实启动存储替身与编排服务两个 uvicorn 进程。"""
from __future__ import annotations

import socket
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

ROOT = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _wait_ready(url: str, timeout: float = 15.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if httpx.get(url, timeout=1.0).status_code == 200:
                return
        except httpx.HTTPError:
            time.sleep(0.2)
    raise RuntimeError(f"service not ready: {url}")


@pytest.fixture(scope="session")
def servers(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("nfsdrill")
    storage_dir = tmp / "stable"
    storage_port, api_port = _free_port(), _free_port()
    env_extra = {
        "PYTHONPATH": str(ROOT),
        "STORAGE_DIR": str(storage_dir),
        "STORAGE_URL": f"http://127.0.0.1:{storage_port}",
    }
    import os
    env = dict(os.environ, **env_extra)
    procs = []
    try:
        procs.append(subprocess.Popen(
            [sys.executable, "-m", "uvicorn",
             "app.storage_server:app", "--host", "127.0.0.1",
             "--port", str(storage_port)],
            cwd=ROOT, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        ))
        procs.append(subprocess.Popen(
            [sys.executable, "-m", "uvicorn",
             "app.coordinator:app", "--host", "127.0.0.1",
             "--port", str(api_port)],
            cwd=ROOT, env=env,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        ))
        _wait_ready(f"http://127.0.0.1:{storage_port}/health")
        _wait_ready(f"http://127.0.0.1:{api_port}/health")
        yield {
            "storage": f"http://127.0.0.1:{storage_port}",
            "api": f"http://127.0.0.1:{api_port}",
            "storage_dir": storage_dir,
        }
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            try:
                out, _ = p.communicate(timeout=5)
                if p.returncode not in (0, -15):
                    print(f"\n--- uvicorn {p.pid} output ---\n"
                          f"{out.decode(errors='replace')}")
            except subprocess.TimeoutExpired:
                p.kill()


@pytest.fixture()
def api(servers):
    c = httpx.Client(base_url=servers["api"], timeout=10)
    c.post("/admin/reset")
    c.post("/admin/storage/restart")  # 每个用例从新验证器/空 overlay 开始
    yield c
    c.close()
