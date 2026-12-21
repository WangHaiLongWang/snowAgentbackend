"""Import only the eight schematic snowboard poses, never videos or student records."""

import argparse
import json
import math
from pathlib import Path

LABELS = {
    "dynamic_short_turn": "short_turns",
    "park_basics": "park_basics",
    "duck_carving": "duck_carving",
    "alpine_carving": "alpine_carving",
    "basic_riding": "basic_riding",
    "alpine_descend": "alpine_descend",
    "freestyle_flat": "freestyle_flat",
    "freestyle_all": "freestyle_all",
}


def import_examples(source):
    examples = {}
    for item in json.loads(source.read_text(encoding="utf-8"))["templates"]:
        key = LABELS.get(item["template_id"])
        if not key:
            continue
        frames = item["landmarks"]
        if not 3 <= len(frames) <= 24:
            raise ValueError("Expected short schematic pose sequences only")
        output = []
        for frame in frames:
            # Keep just the body outline (shoulders, elbows, wrists, hips, knees, ankles).
            pts = [
                [round(float(frame[i][axis]) * 1000) for axis in ("x", "y")]
                for i in (11, 12, 13, 14, 15, 16, 23, 24, 25, 26, 27, 28)
            ]
            if not all(0 <= v <= 1000 and math.isfinite(v) for p in pts for v in p):
                raise ValueError("Invalid normalised coordinates")
            output.append(pts)
        examples[key] = output
    if set(examples) != set(LABELS.values()):
        raise ValueError("Missing schematic styles")
    return examples


if __name__ == "__main__":
    cli = argparse.ArgumentParser()
    cli.add_argument("source", type=Path)
    cli.add_argument("destination", type=Path)
    args = cli.parse_args()
    result = import_examples(args.source)
    args.destination.write_text(json.dumps(result, separators=(",", ":")) + "\n", encoding="utf-8")
    print({k: len(v) for k, v in result.items()})
