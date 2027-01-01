"""Cross-check speaker display, filtered transcripts and the home page on disposable data."""
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]/"voicedesk"))
from unittest.mock import patch

import history_routes
import history_worker
from identity_overlay import OverlayView, overlay_path
from identity_workflow import change_identity, raw_profiles, read_identity
import voice_incremental
import voice_release
from voice_visibility import overview
from voice_workflow import (
    CorrectionIdentityConflict,
    append_decision,
    latest_corrections,
    present_segment,
    segment_fingerprint,
)


class AutoVoiceTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.history = self.root / "history.sqlite"
        self.matches = self.root / "auto-matches.sqlite"
        self.enterContext(patch.object(history_routes, "DB", self.history))
        self.enterContext(patch.object(voice_incremental, "STATE", self.root / "state.json"))
        history_worker.init(self.history)
        self.sha = "0" * 64
        self.model = "synthetic"
        self.segments = [
            dict(start=i, end=i + 0.8, text=f"line {i}", global_id=sid)
            for i, sid in enumerate(["x", "x", "b", "x"])
        ]
        # The first two turns are in the preceding hour, even on a UTC CI host.
        timeline = [dict(fileStart=0, fileEnd=10, recordedStart="2000-01-01T01:59:58Z")]
        with history_worker.connection(self.history) as db:
            db.executemany(
                "INSERT INTO speakers(id,name,seconds,samples,encoder) VALUES(?,?,0,0,'test')",
                [("a", "Person A"), ("b", "Person B"), ("x", None)],
            )
            db.execute(
                "INSERT INTO sources(asset,revision,sha,timeline,state) VALUES('test','1',?,?,'complete')",
                (self.sha, json.dumps(timeline)),
            )
        self.write_chunk(self.model, self.segments)
        with closing(sqlite3.connect(self.matches)) as db, db:
            db.execute("""CREATE TABLE matches(
                sha TEXT, model TEXT, chunk_idx INTEGER, segment_idx INTEGER,
                revision TEXT, sid TEXT, score REAL,
                PRIMARY KEY(sha,model,chunk_idx,segment_idx))""")
            for index, seg in enumerate(self.segments):
                # The fourth prediction intentionally belongs to a superseded turn.
                revision = segment_fingerprint(seg) if index != 3 else "obsolete"
                db.execute(
                    "INSERT INTO matches VALUES(?,?,0,?,?,'a',0.9)",
                    (self.sha, self.model, index, revision),
                )

    def write_chunk(self, model, segments, duration=10):
        with history_worker.connection(self.history) as db:
            db.execute(
                "INSERT OR REPLACE INTO chunks VALUES(?,?,0,0,?,?)",
                (self.sha, model, duration, json.dumps(dict(segments=segments))),
            )

    def edit(self, index, operation, sid=None, **kwargs):
        return append_decision(
            self.history, self.sha, self.model, 0, index,
            self.segments[index], operation, sid, **kwargs,
        )

    def assert_views(self, expected, confirmed=0):
        """Use the production readers independently, including the sid candidate filter."""
        decisions = latest_corrections(self.history)
        with history_worker.connection(self.history) as db:
            identity = read_identity(self.history, raw_profiles(db))
            view = OverlayView(overlay_path(self.history), identity, [self.sha])
            detail = [
                present_segment(segment, self.sha, self.model, 0, i, decisions,
                                identity.names, identity, view)
                for i, segment in enumerate(self.segments)
            ]
            self.assertEqual([r["display_name"] for r in detail], expected)
            for sid in ("a", "b"):
                if identity.canonical(sid) != sid:
                    continue
                hits = history_routes.speaker_segments(db, sid, decisions, identity)
                self.assertEqual(
                    [row["segment_ref"]["segment_index"] for _, row in hits],
                    [i for i, name in enumerate(expected) if name == identity.names[sid]],
                )
        result = overview(self.history)
        self.assertEqual(result["total"], len(expected))
        self.assertEqual(result["named"], sum(bool(x) for x in expected))
        self.assertEqual(result["confirmed"], confirmed)
        self.assertEqual(result["named"] + result["anonymous"] + result["pending"], len(expected))
        self.assertEqual(result["latest_speech_day"], "2000-01-01")
        self.assertEqual(result["latest_speech_hour"], 10)
        hours = result["days"][0]["hours"]
        for hour, names in (("9", expected[:2]), ("10", expected[2:])):
            self.assertEqual(hours[hour]["total"], len(names))
            self.assertEqual(hours[hour]["named"], sum(bool(x) for x in names))
        return detail

    def test_new_install_without_published_gallery(self):
        before = self.history.read_bytes()
        detail = self.assert_views(["Person A", "Person A", "Person B", None])
        self.assertEqual(detail[0]["identity_lane"], "auto_voice")
        self.assertIsNone(detail[0]["confirmed_name"])
        self.assertEqual(detail[2]["confirmed_name"], "Person B")
        self.assertEqual(self.history.read_bytes(), before)

    def test_manual_unknown_assignment_and_resets(self):
        self.edit(0, "unknown")
        self.assert_views([None, "Person A", "Person B", None])
        self.edit(3, "assign", "a")
        self.assert_views([None, "Person A", "Person B", "Person A"], confirmed=1)
        self.edit(0, "reset")
        self.assert_views(["Person A", "Person A", "Person B", "Person A"], confirmed=1)
        self.edit(3, "reset")
        self.assert_views(["Person A", "Person A", "Person B", None])

    def test_stale_editor_cannot_overwrite_newer_correction(self):
        self.edit(0, "unknown", correction_revision=0)
        with self.assertRaises(CorrectionIdentityConflict):
            self.edit(0, "assign", "a", correction_revision=0)
        self.assert_views([None, "Person A", "Person B", None])

    def test_retranscription_invalidates_prediction_and_correction(self):
        self.edit(0, "assign", "b")
        self.assert_views(["Person B", "Person A", "Person B", None], confirmed=1)
        self.segments[0]["text"] = "updated synthetic turn"
        self.write_chunk(self.model, self.segments)
        rows = self.assert_views([None, "Person A", "Person B", None])
        self.assertTrue(rows[0]["correction_stale"])

    def test_match_removal_invalidates_wal_and_summary_caches(self):
        with closing(sqlite3.connect(self.matches)) as db:
            db.execute("PRAGMA journal_mode=WAL")
            self.assert_views(["Person A", "Person A", "Person B", None])
            before = history_routes.history_view_signature()
            with db:
                db.execute("DELETE FROM matches WHERE sid='a'")
            self.assertNotEqual(history_routes.history_view_signature(), before)
            self.assert_views([None, None, "Person B", None])

    def test_merge_and_undo_follow_current_identity(self):
        with history_worker.connection(self.history) as db:
            people = raw_profiles(db)
        merged = change_identity(self.history, people, 0, lambda _: [("merge", "a", "b", None, None)])
        self.assert_views(["Person B", "Person B", "Person B", None])
        change_identity(self.history, people, merged["revision"],
                        lambda _: [("undo", "a", None, None, merged["event_id"])])
        self.assert_views(["Person A", "Person A", "Person B", None])

    def test_one_selected_model_per_recording_and_no_phantom_rows_after_delete(self):
        self.write_chunk("alternate", [self.segments[2]], duration=4)
        self.assert_views(["Person A", "Person A", "Person B", None])
        (self.root / "history-plan.json").write_text(json.dumps({"model": "alternate"}), encoding="utf8")
        result = overview(self.history)
        self.assertEqual((result["total"], result["named"]), (1, 1))
        with history_worker.connection(self.history) as db:
            db.execute("DELETE FROM chunks")
        self.assertEqual(overview(self.history)["days"], [])

    def test_published_name_wins_and_anonymous_turns_can_move_back(self):
        release_path = self.root / "release.sqlite"
        with closing(sqlite3.connect(release_path)) as db, db:
            db.executescript("""
                CREATE TABLE speakers(sid, number);
                INSERT INTO speakers VALUES ('vdw-1', 1);
                CREATE TABLE activity(target_id, day, hour, count, seconds);
                CREATE TABLE origins(target_id, sha);
                CREATE TABLE chunks(sha, model, idx);
                CREATE TABLE turns(sha,model,chunk_idx,segment_idx,revision,original_id,target_id,score);
            """)
            db.execute("INSERT INTO chunks VALUES(?,?,0)", (self.sha, self.model))
            for i, segment in enumerate(self.segments):
                db.execute("INSERT INTO turns VALUES(?,?,0,?,?,?,?,0.9)",
                           (self.sha, self.model, i, segment_fingerprint(segment),
                            segment["global_id"], "b" if i == 2 else "vdw-1"))
            release = voice_release.Release(release_path, self.root, {"version": "fixture", "events": 0}, db)
        with patch.object(voice_release, "current", return_value=release), \
                patch.object(release, "gallery_ok", return_value=True):
            self.assert_views(["Person A", "Person A", "Person B", None])
            self.assertEqual(release.summary()[2]["a"], 2)
            with closing(sqlite3.connect(self.matches)) as db, db:
                db.execute("DELETE FROM matches WHERE segment_idx=1")
            detail = self.assert_views(["Person A", None, "Person B", None])
            self.assertEqual(detail[1]["display_global_id"], "vdw-1")
            self.assertEqual(release.summary()[2]["a"], 1)


if __name__ == "__main__":
    unittest.main()
