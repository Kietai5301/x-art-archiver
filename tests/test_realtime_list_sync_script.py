from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

from x_art_archiver.db import ArchiveDb

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS_DIR))

from sync_realtime_list import (  # noqa: E402
    ArtistRef,
    _parse_member_profiles_page,
    build_sync_plan,
    clear_resolved_pending_removals,
    load_enabled_artists,
)


class RealtimeListSyncScriptTests(unittest.TestCase):
    def test_load_enabled_artists_excludes_disabled_and_missing_user_ids(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "app.db"
            conn = sqlite3.connect(path)
            try:
                conn.execute("CREATE TABLE artists (username TEXT, user_id TEXT, enabled INTEGER)")
                conn.executemany(
                    "INSERT INTO artists VALUES (?, ?, ?)",
                    [
                        ("enabled", "101", 1),
                        ("disabled", "102", 0),
                        ("missing", None, 1),
                        ("blank", "", 1),
                        ("suspended", "103", 1),
                        ("individual", "104", 1),
                    ],
                )
                conn.commit()
            finally:
                conn.close()

            db = ArchiveDb(path)
            db.set_artist_health_state("suspended", "suspended", "X account unavailable")
            db.set_artist_realtime_source("individual", "individual")
            result = load_enabled_artists(path)

        self.assertEqual(result, {"101": ArtistRef(username="enabled", user_id="101")})

    def test_build_sync_plan_adds_missing_and_removes_database_extras(self):
        desired = {
            "101": ArtistRef("keep", "101"),
            "102": ArtistRef("add", "102"),
        }
        actual = {
            "101": ArtistRef("keep_live", "101"),
            "103": ArtistRef("deleted_from_db", "103"),
        }

        plan = build_sync_plan(desired, actual)

        self.assertEqual(plan.unchanged, 1)
        self.assertEqual(plan.add, (ArtistRef("add", "102"),))
        self.assertEqual(plan.remove, (ArtistRef("deleted_from_db", "103"),))

    def test_clear_resolved_pending_removals_keeps_still_present_members(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = ArchiveDb(Path(tmp) / "app.db")
            for user_id, username in (("103", "removed"), ("104", "still_present")):
                db.record_pending_list_operation(
                    operation="remove",
                    list_id="123",
                    user_id=user_id,
                    username=username,
                    error="temporary failure",
                )

            cleared = clear_resolved_pending_removals(
                db,
                list_id="123",
                actual={"104": ArtistRef("still_present", "104")},
            )
            remaining = db.list_pending_list_operations(operation="remove", list_id="123")

        self.assertEqual(cleared, 1)
        self.assertEqual([row["user_id"] for row in remaining], ["104"])

    def test_parse_member_profiles_uses_username_and_entry_id_fallback(self):
        data = {
            "data": {
                "list": {
                    "members_timeline": {
                        "timeline": {
                            "instructions": [
                                {
                                    "entries": [
                                        {
                                            "entryId": "user-101",
                                            "content": {
                                                "itemContent": {
                                                    "user_results": {
                                                        "result": {
                                                            "rest_id": "101",
                                                            "legacy": {"screen_name": "artist"},
                                                        }
                                                    }
                                                }
                                            },
                                        },
                                        {
                                            "entryId": "user-102",
                                            "content": {"itemContent": {"user_results": {"result": {}}}},
                                        },
                                        {
                                            "entryId": "cursor-bottom-0",
                                            "content": {"value": "cursor-value"},
                                        },
                                    ]
                                }
                            ]
                        }
                    }
                }
            }
        }

        members, cursor = _parse_member_profiles_page(data)

        self.assertEqual(members["101"], ArtistRef("artist", "101"))
        self.assertEqual(members["102"], ArtistRef("user-102", "102"))
        self.assertEqual(cursor, "cursor-value")


if __name__ == "__main__":
    unittest.main()
