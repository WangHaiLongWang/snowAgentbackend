"""Isolated integration server for Playwright. No production data or model traffic."""

import io
import sys
import tempfile
import threading
from pathlib import Path

import av
import numpy as np
import uvicorn
from fastapi.responses import Response

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from conftest import LocalReplies, allow_test_jobs, evidence

from coach.api.main import create_app
from coach.config import settings
from coach.migrate import Database, upgrade
from coach.worker import Worker


def make_clip():
    content = io.BytesIO()
    with av.open(content, "w", format="mp4") as output:
        stream = output.add_stream("libx264", rate=10)
        stream.width, stream.height = 320, 240
        stream.pix_fmt = "yuv420p"
        for n in range(40):
            img = np.full((240, 320, 3), (50, 108, 110), np.uint8)
            img[100:140, 10 + n * 6 : 50 + n * 6, :] = (184, 244, 128)
            output.mux(stream.encode(av.VideoFrame.from_ndarray(img, format="rgb24")))
        output.mux(stream.encode())
    return content.getvalue()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="snow-coach-e2e-") as path:
        config = settings(
            {
                "AGENT_DATA_ROOT": path,
                "AGENT_ORIGINS": "http://127.0.0.1:15174",
                "OPENAI_API_KEY": "local-only",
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
        fake = LocalReplies()
        app = create_app(db, fake)
        clip = make_clip()

        @app.get("/fixture.mp4")
        def get_clip():
            return Response(clip, media_type="video/mp4")

        worker = Worker(db, fake, evidence)
        worker.cleanup()
        threading.Thread(target=worker.run, daemon=True).start()
        uvicorn.run(app, host="127.0.0.1", port=18000, log_level="warning")
        db.engine.dispose()
