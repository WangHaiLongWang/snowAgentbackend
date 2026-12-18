"""Measure local queue latency and the blank-video rejection path with no network."""

import io
import json
import math
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import av
import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from conftest import LocalReplies, allow_test_jobs, upload, visit

from coach.api.main import create_app
from coach.config import API, settings
from coach.migrate import Database, upgrade
from coach.worker import Worker


def black_clip():
    f = io.BytesIO()
    with av.open(f, mode="w", format="mp4") as out:
        video = out.add_stream("libx264", rate=24)
        video.width, video.height = 1280, 720
        video.pix_fmt = "yuv420p"
        video.options = {"preset": "ultrafast"}
        pixels = np.zeros((720, 1280, 3), dtype=np.uint8)
        for _ in range(30 * 24):
            out.mux(video.encode(av.VideoFrame.from_ndarray(pixels, format="rgb24")))
        out.mux(video.encode())
    return f.getvalue()


def p95(values):
    return round(sorted(values)[math.ceil(0.95 * len(values)) - 1], 1)


def main(tmp):
    config = settings(
        {
            "AGENT_DATA_ROOT": str(tmp),
            "OPENAI_API_KEY": "offline",
            "OPENAI_BASE_URL": "https://example.invalid/v1",
            "VISION_USE_CHAT_ENDPOINT": "1",
            "VIDEO_ANALYSIS_ENABLED": "1",
            "VIDEO_REVIEWED_SKILLS": "ski:turns",
            "VISION_ONLY_SKILLS": "ski:turns",
        }
    )
    allow_test_jobs(config)
    db = Database(config)
    upgrade(db)
    gateway = LocalReplies()
    worker = Worker(db, gateway)
    worker.cleanup()
    app = create_app(db, gateway)
    clients = [visit(app) for _ in range(5)]
    clip = black_clip()
    upload_ms, query_ms, total_ms = [], [], []

    def enqueue(pair):
        i, client = pair
        start = time.perf_counter()
        r = upload(client, f"bench-{i}", movie=clip)
        assert r.status_code == 202, r.status_code
        upload_ms.append(1000 * (time.perf_counter() - start))
        return client, API + "/analyses/" + r.json()["analysis_id"], time.perf_counter()

    def measure(job):
        c, url, queued = job
        start = time.perf_counter()
        item = c.get(url).json()
        query_ms.append(1000 * (time.perf_counter() - start))
        assert item["status"] == "needs_reshoot", item["status"]
        return 1000 * (time.perf_counter() - queued)

    for i in range(30):
        job = enqueue((i, clients[i % 5]))
        assert worker.run_once()
        total_ms.append(measure(job))
        if (i + 1) % 10 == 0:
            print("Sequential", i + 1, flush=True)
    with ThreadPoolExecutor(max_workers=5) as pool:
        batch = list(pool.map(enqueue, enumerate(clients, start=30)))
    for _ in batch:
        assert worker.run_once()
    concurrent = [measure(job) for job in batch]
    assert not gateway.calls
    print(
        json.dumps(
            {
                "payload_bytes": len(clip),
                "upload_p95_ms": p95(upload_ms),
                "status_p95_ms": p95(query_ms),
                "reject_p95_ms": p95(total_ms),
                "batch_ms": round(max(concurrent), 1),
                "cloud_calls": len(gateway.calls),
                "sequential": 30,
                "concurrent": 5,
            },
            indent=2,
        )
    )
    for client in clients:
        client.close()
    db.engine.dispose()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        main(Path(folder))
