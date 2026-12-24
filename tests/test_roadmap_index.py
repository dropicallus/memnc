from pathlib import Path

from scripts.roadmap_index import build

ROOT = Path(__file__).resolve().parents[1]


def test_roadmap_index_is_up_to_date():
    roadmap = ROOT / "docs" / "roadmap.md"
    index = ROOT / "docs" / "roadmap.index.md"
    assert index.read_text(encoding="utf-8") == build(roadmap), (
        "docs/roadmap.index.md is stale; run `python scripts/roadmap_index.py docs/roadmap.md`"
    )
