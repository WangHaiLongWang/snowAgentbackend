import os
import subprocess
import sys
import time
from pathlib import Path

import pytest
from conftest import LocalReplies, evidence, offline_config, upload

from coach.config import API, ROOT
from coach.status import inspect_state
from coach.storage.database import Database
from coach.storage.tables import Analysis
from coach.worker import Worker


def claim_from_process(folder, child_id):
    db = Database(offline_config(folder))
    worker = Worker(db, LocalReplies(), evidence)
    (folder / f"{child_id}.ready").touch()
    deadline = time.monotonic() + 60
    while len(list(folder.glob("*.ready"))) < 3:
        if time.monotonic() > deadline:
            raise TimeoutError("Waiting for peer workers")
        time.sleep(0.02)
    (folder / f"{child_id}.result").write_text(str(int(worker.run_once())), encoding="ascii")
    db.engine.dispose()


def test_three_independent_workers(client, database):
    aid = upload(client).json()["analysis_id"]
    folder = database.config.root
    children = []
    try:
        for i in range(3):
            children.append(
                subprocess.Popen(
                    [sys.executable, "-B", __file__, str(folder), str(i)],
                    env={**os.environ, "PYTHONPATH": str(ROOT)},
                )
            )
        assert all(child.wait(timeout=90) == 0 for child in children)
        assert sorted(p.read_text(encoding="ascii") for p in folder.glob("*.result")) == ["0", "0", "1"]
        assert client.get(f"{API}/analyses/{aid}").json()["status"] == "succeeded"
    finally:
        for child in children:
            if child.poll() is None:
                child.terminate()
                child.wait(timeout=5)


def test_backlog_and_heartbeat_alerts(client, worker, database):
    assert "worker_not_ready" in inspect_state(database)["alerts"]
    worker.cleanup()
    assert not inspect_state(database)["alerts"]
    aid = upload(client).json()["analysis_id"]
    with database.write() as db:
        db.get(Analysis, aid).next_run_at = time.time() - 100
    assert "queue_wait_over_90s" in inspect_state(database)["alerts"]
    worker.run_once()
    assert not inspect_state(database)["alerts"]


@pytest.mark.parametrize(
    "output",
    [
        "从你上传的视频中可以看到你在向后倒。",
        "第99秒处可以看到你有这个问题。",
        "你可以直接上大跳台。",
    ],
)
def test_unsupported_coaching_does_not_enter_memory(output, client, fake):
    fake.callback = lambda **kw: output
    cid = client.post(API + "/conversations", json={}).json()["conversation_id"]
    path = f"{API}/conversations/{cid}/messages"
    r = client.post(path, json={"message": "请分析我的视频"})
    assert r.status_code == 502
    assert not client.get(path).json()["items"]


if __name__ == "__main__":
    claim_from_process(Path(sys.argv[1]), sys.argv[2])
