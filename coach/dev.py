"""Start the local development stack. No model calls are made by --check."""

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

from coach.config import ROOT, settings
from coach.migrate import Database, upgrade


def get(url):
    request = Request(url, headers={"Accept": "text/html" if url.endswith(".html") else "application/json"})
    with build_opener(ProxyHandler({})).open(request, timeout=3) as res:
        return res.read()


def local_coach_port():
    # Keep the existing service on 8000 intact and point Vite at our actual port.
    with socket.socket() as candidate:
        try:
            # Windows permits a loopback bind over some wildcard listeners.
            # Check the wildcard as well, without ever listening on it.
            if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                candidate.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
                candidate.bind(("0.0.0.0", 8000))
            else:
                candidate.bind(("127.0.0.1", 8000))
        except OSError:
            return 8001
    return 8000


def node_for_vite(with_admin):
    node = shutil.which("node")
    if not node:
        raise SystemExit("Node.js is required")
    if with_admin:
        version = subprocess.check_output([node, "-p", "process.versions.node"], text=True)
        major, minor = map(int, version.strip().split(".")[:2])
        if not ((major == 20 and minor >= 19) or (major, minor) >= (22, 12)):
            # nvm-windows may point to an older Node for a different project.
            home = os.getenv("NVM_HOME")
            if os.name == "nt" and home:
                for path in sorted(Path(home).glob("v22.*/node.exe"), reverse=True):
                    if int(path.parent.name.split(".")[1]) >= 12:
                        return str(path)
            raise SystemExit("The admin app needs Node 20.19+ or 22.12+")
    return node


def launch(with_admin=False, check=False):
    config = settings()
    if config.production:
        raise SystemExit("Use the production service commands instead of the development launcher.")
    python = sys.executable
    node = node_for_vite(with_admin)
    coach_port = local_coach_port()
    servers = [
        (
            "Flask",
            ROOT,
            [
                python,
                "-m",
                "flask",
                "--app",
                "run:app",
                "run",
                "--no-debugger",
                "--no-reload",
                "--port",
                "5000",
            ],
            5000,
            "/api/resort/beidahu/slopes",
        ),
        (
            "FastAPI",
            ROOT,
            [
                python,
                "-m",
                "uvicorn",
                "coach.api.main:app",
                "--host",
                "127.0.0.1",
                "--port",
                str(coach_port),
            ],
            coach_port,
            "/health/ready",
        ),
        ("worker", ROOT, [python, "-m", "coach.worker"], None, None),
    ]
    projects = [("web", ROOT.parent / "frontend" / "snowagent-web", 5174)]
    if with_admin:
        projects.append(("admin", ROOT.parent / "background", 5173))
    for name, path, port in projects:
        vite = path / "node_modules/vite/bin/vite.js"
        if not vite.is_file():
            raise SystemExit(f"Missing {name} dependencies. Run npm ci in {path}")
        servers.append(
            (
                name,
                path,
                [node, str(vite), "--host", "127.0.0.1", "--port", str(port), "--strictPort"],
                port,
                "/index.html",
            )
        )
    for name, _, _, port, _ in servers:
        if port:
            try:
                with socket.socket() as s:
                    s.bind(("127.0.0.1", port))
            except OSError:
                raise SystemExit(
                    f"Port {port} is in use ({name}). No existing process was stopped."
                ) from None
    db = Database(config)
    upgrade(db)
    db.engine.dispose()
    # Initialize the shared resort database before the web and scheduler processes race to create it.
    subprocess.run([python, "-m", "flask", "--app", "run:app", "db", "upgrade"], cwd=ROOT, check=True)
    if not check:
        servers.append(("weather", ROOT, [python, "-m", "app.task.weather_updater"], None, None))
    processes = {}
    try:
        for name, path, cmd, _, _ in servers:
            env = {**os.environ, "PYTHONUTF8": "1"}
            if name == "web":
                env["COACH_PROXY"] = f"http://127.0.0.1:{coach_port}"
            processes[name] = subprocess.Popen(cmd, cwd=path, env=env)
        remaining = {
            name: f"http://127.0.0.1:{port}{suffix}" for name, _, _, port, suffix in servers if port
        }
        deadline = time.monotonic() + 90
        errors = {}
        while True:
            for name, proc in processes.items():
                if proc.poll() is not None:
                    raise SystemExit(f"{name} exited unexpectedly ({proc.returncode})")
            if remaining:
                if time.monotonic() >= deadline:
                    raise SystemExit(f"Readiness timeout: {remaining} {errors}")
                for name, url in list(remaining.items()):
                    try:
                        result = get(url)
                        if name == "FastAPI" and not json.loads(result)["worker"]:
                            errors[name] = "waiting for worker heartbeat"
                            continue
                        print(f"{name} ready", flush=True)
                        del remaining[name]
                    except (URLError, TimeoutError, ConnectionError) as exc:
                        errors[name] = str(exc)
                if not remaining:
                    get("http://127.0.0.1:5174/api/resort/beidahu/weather")
                    # Check the proxy without issuing a guest account.
                    try:
                        get("http://127.0.0.1:5174/api/agent/v2/capabilities")
                    except URLError as err:
                        if getattr(err, "code", None) != 401:
                            raise
                    else:
                        raise SystemExit("Expected the v2 guest session guard")
                    print("SnowAgent ready: http://127.0.0.1:5174/#/agent/chat", flush=True)
                    if check:
                        return
            time.sleep(0.6)
    finally:
        for process in reversed(list(processes.values())):
            if process.poll() is None:
                process.terminate()
        for process in processes.values():
            try:
                process.wait(timeout=6)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--with-admin", action="store_true")
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    try:
        launch(args.with_admin, args.check)
    except KeyboardInterrupt:
        print("SnowAgent stopped")
