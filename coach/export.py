"""Export the public HTTP contract for type generation, no database connection."""

import json

from coach.api.main import app
from coach.config import ROOT

if __name__ == "__main__":
    output = ROOT / "docs" / "agent" / "openapi.json"
    output.write_text(json.dumps(app.openapi(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
