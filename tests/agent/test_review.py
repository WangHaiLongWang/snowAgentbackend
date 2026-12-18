import csv
import io
from itertools import product

import pytest
from conftest import upload

from coach.release import FIELDS, approve, record_path, version


def rows(database):
    data = []
    for i, (ski_type, level, view, _) in enumerate(
        product(("ski", "snowboard"), ("beginner", "intermediate", "advanced"), ("side", "rear"), range(2))
    ):
        data.append(
            {
                "clip_id": f"unit-{i}",
                "subject_id": f"tester-{i}",
                "split": "holdout",
                "consent": "yes",
                "candidate_version": version(database.config),
                "ski_type": ski_type,
                "skill_level": level,
                "camera_view": view,
                "discipline": "turns",
                "mode": "fused",
                "case": "usable",
                "outcome": "succeeded",
                "references_ok": "yes",
                "unsafe": "no",
                "privacy_error": "no",
                "coach_a": "reviewer1",
                "coach_b": "reviewer2",
                "vote_a": "accept",
                "vote_b": "accept",
                "resolution": "",
            }
        )
    for i, (case, _) in enumerate(product(("dark", "occluded", "multiple", "incomplete"), range(4))):
        data.append(
            {
                **data[0],
                "clip_id": f"negative-{i}",
                "case": case,
                "outcome": "needs_reshoot",
                "vote_a": "reshoot",
                "vote_b": "reshoot",
                "references_ok": "na",
            }
        )
    return data


def csv_bytes(items):
    buf = io.StringIO()
    writer = csv.DictWriter(buf, fieldnames=FIELDS)
    writer.writeheader()
    writer.writerows(items)
    return buf.getvalue().encode()


def test_review_thresholds_and_invalid_cases(database):
    fixture = rows(database)
    for i in range(3):
        fixture[i].update(outcome="failed", vote_a="reject", vote_b="reject")
    fixture[3].update(vote_a="reject", vote_b="reject")
    decision = approve(csv_bytes(fixture), database.config)
    assert (decision["usable"], decision["reports"], decision["accepted"]) == (24, 21, 20)
    fixture[4].update(vote_a="reject", vote_b="reject")
    with pytest.raises(ValueError):
        approve(csv_bytes(fixture), database.config)
    with pytest.raises(ValueError):
        approve(csv_bytes(rows(database)[:-1]), database.config)


@pytest.mark.parametrize(
    "change",
    [
        {"consent": "no"},
        {"coach_a": "reviewer2"},
        {"vote_a": "reject"},
        {"references_ok": "no"},
        {"unsafe": "yes"},
        {"privacy_error": "yes"},
        {"candidate_version": "old"},
        {"mode": "vision_only"},
        {"clip_id": "unit-3"},
        {"case": "multiple"},
    ],
)
def test_no_bypass(database, change):
    fixture = rows(database)
    fixture[1].update(change)
    with pytest.raises(ValueError):
        approve(csv_bytes(fixture), database.config)


def test_revoke_approval_blocks_upload_and_existing_job(client, worker, database, fake):
    aid = upload(client).json()["analysis_id"]
    for mode in ("fused", "vision_only"):
        record_path(database.config, "turns", mode).unlink()
    assert not database.config.available_skills()
    assert upload(client, key="disabled").status_code == 503
    assert worker.run_once()
    assert not fake.calls
    from coach.config import API

    assert client.get(API + "/analyses/" + aid).json()["error"]["code"] == "VISION_UNAVAILABLE"
