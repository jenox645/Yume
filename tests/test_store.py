"""The SQLite cache."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent / "server"))


def test_a_cache_from_before_categories_is_kept(tmp_path):
    import sqlite3

    from _store import Store

    db = sqlite3.connect(tmp_path / "old.db")
    db.execute(
        "CREATE TABLE videos (video_key TEXT PRIMARY KEY, url TEXT, title TEXT, duration REAL, regions TEXT, last_used REAL)"
    )
    db.execute("INSERT INTO videos VALUES ('v', 'https://x', 'Old', 60.0, NULL, 9999999999.0)")
    db.commit()
    db.close()
    for _ in range(2):  # and opened again, with the column there
        store = Store(tmp_path / "old.db")
        assert store.get_video("v")["title"] == "Old"
        store.put_category("v", "Music")
        assert store.get_video("v")["category"] == "Music"
        store._db.close()


def test_store_roundtrip(store):
    store.put_video("v", "https://x", "Title", None, None)
    store.put_video("v", "https://x", "", 60.0, [[0, 30], [30, 60]])
    v = store.get_video("v")
    assert v["title"] == "Title"  # an empty title does not overwrite
    assert v["regions"] == [(0, 30), (30, 60)]
    store.put_video("v", "https://x", "", None, None)  # NULLs keep the plan
    assert store.get_video("v")["regions"] == [(0, 30), (30, 60)]

    store.put_transcript("v", "ja", "m", 0.0, 30.0, [{"start": 1, "end": 2, "text": "あ"}])
    assert store.get_transcripts("v", "ja", "m") == {(0.0, 30.0): [{"start": 1, "end": 2, "text": "あ"}]}
    assert store.get_transcripts("v", "zh", "m") == {}  # language is part of the key

    store.put_translation("ja", "English", "t1", "あ", "ah")
    assert store.get_translations("ja", "English", "t1", ["あ", "い"]) == {"あ": "ah"}
    assert store.get_translations("ja", "English", None, ["あ"]) == {"あ": "ah"}
    assert store.get_translations("ja", "French", "t1", ["あ"]) == {}

    lib = store.library()
    assert lib[0]["video_key"] == "v" and lib[0]["regions_done"] == 1 and lib[0]["regions_total"] == 2
    store.delete_video("v")
    assert store.library() == [] and store.get_transcripts("v", "ja", "m") == {}
