"""Opt-in model smoke tests with synthetic content only."""

import argparse
import io
import tempfile
from dataclasses import replace
from pathlib import Path

import httpx
from PIL import Image, ImageDraw

from coach.config import settings
from coach.domain.contracts import CoachError
from coach.models.gateway import Gateway, parse_object


def shapes():
    output = []
    for i, (shape, color) in enumerate((("ellipse", "red"), ("rectangle", "blue"))):
        canvas = Image.new("RGB", (280, 280), "white")
        getattr(ImageDraw.Draw(canvas), shape)((40, 40, 240, 240), fill=color)
        with io.BytesIO() as f:
            canvas.save(f, "JPEG")
            output.append(f.getvalue())
    return output


def probe_vision(gateway):
    images = shapes()
    expected = ["red_circle", "blue_square"]
    for trial in range(2):
        frames = [(f"image{i}", image) for i, image in enumerate(images)]
        raw = gateway.invoke(
            system="You classify geometric shapes in images.",
            instruction='Return only JSON {"shapes":["color_shape", ...]} for each image in order. '
            "Colors and shapes in lowercase English. A square is a square.",
            context={"action": "identify one object in each image"},
            frames=frames,
        )
        if parse_object(raw).get("shapes") != expected:
            raise ValueError("incorrect shapes or sequence")
        images.reverse()
        expected.reverse()


def probe_workflow(config):
    """Run through HTTP against a disposable Agent database with no user records."""
    from fastapi.testclient import TestClient

    from coach.api.main import create_app
    from coach.config import API
    from coach.migrate import upgrade
    from coach.storage.database import Database

    with tempfile.TemporaryDirectory() as temp:
        root = Path(temp)
        cfg = replace(
            config,
            root=root,
            database_url=f"sqlite:///{root.as_posix()}/probe.sqlite",
            media=root / "media",
            production=False,
            video_enabled=False,
        )
        db = Database(cfg)
        upgrade(db)
        try:
            with TestClient(create_app(db)) as c:
                guest = c.post(API + "/sessions/guest")
                guest.raise_for_status()
                c.headers["X-CSRF-Token"] = guest.json()["csrf_token"]
                conv = c.post(API + "/conversations", json={})
                conv.raise_for_status()
                messages = API + "/conversations/" + conv.json()["conversation_id"] + "/messages"
                for i, text in enumerate(
                    [
                        "我的练习代号是雪松，我是单板初学者。只回复收到。",
                        "我练哪种板？练习代号是什么？只答这两项。",
                    ]
                ):
                    c.headers["Idempotency-Key"] = f"probe-{i}"
                    reply = c.post(messages, json={"message": text})
                    reply.raise_for_status()
                answer = reply.json()["response"]
                if (
                    "雪松" not in answer
                    or "单板" not in answer
                    or len(c.get(messages).json()["items"]) != 4
                ):
                    raise ValueError("chat memory")
                print("two turns, recall and history OK", flush=True)
                c.headers["Idempotency-Key"] = "probe-plan"
                plan = c.post(
                    API + "/plans",
                    json={
                        "ski_type": "snowboard",
                        "skill_level": "beginner",
                        "goals": "学习如何低速侧滑并停住",
                        "sessions_per_week": 2,
                    },
                )
                plan.raise_for_status()
                if len(plan.json()["sessions"]) != 2 or plan.json()["drill"]["drill_id"] != "board_stop_01":
                    raise ValueError("plan")
                print("structured weekly plan OK", flush=True)
        finally:
            db.engine.dispose()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--chat", action="store_true")
    parser.add_argument("--workflow", action="store_true")
    parser.add_argument("--vision", action="store_true")
    parser.add_argument(
        "--test-chat-endpoint",
        action="store_true",
        help="Probe configured chat endpoint with synthetic images only",
    )
    args = parser.parse_args()
    config = settings()
    if args.workflow:
        probe_workflow(config)
    if args.chat:
        result = Gateway(config).invoke(
            instruction="只回复雪场的中文名称，不要标点。", context={"雪场": "北大湖"}
        )
        if "北大湖" not in result:
            raise ValueError("invalid text result")
        print("text OK", config.chat_model)
    if args.vision or args.test_chat_endpoint:
        if args.test_chat_endpoint:
            config = replace(
                config,
                vision_key=config.chat_key,
                vision_base=config.chat_base,
                vision_model=config.chat_model,
            )
        marker = config.root / "vision.verified"
        if not args.test_chat_endpoint and marker.is_file():
            marker.write_text("", encoding="ascii")
        probe_vision(Gateway(config))
        print("two-image probe OK", config.vision_model)
        if not args.test_chat_endpoint:
            config.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            marker.write_text(config.vision_fingerprint, encoding="ascii")
    if not (args.vision or args.test_chat_endpoint or args.chat or args.workflow):
        parser.error("Select a probe")


if __name__ == "__main__":
    try:
        main()
    except CoachError as exc:
        raise SystemExit(exc.code)
    except httpx.HTTPError:
        raise SystemExit("workflow HTTP check failed")
    except (ValueError, TypeError):
        raise SystemExit("model response failed validation")
