from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from app.services.chart_annotation_store import ChartAnnotationStore


class ChartAnnotationStoreTests(unittest.TestCase):
    def make_store(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return ChartAnnotationStore(Path(directory.name) / "annotations.duckdb")

    def test_add_list_and_delete_are_scoped_per_ticker(self):
        store = self.make_store()
        store.add(ticker="002440", point1_date="2026-06-01", point1_price=10.5,
                   point2_date="2026-07-01", point2_price=12.0)
        other = store.add(ticker="600519", point1_date="2026-06-01", point1_price=1500,
                           point2_date="2026-07-01", point2_price=1600)

        lines = store.list_for_ticker("002440")
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["point1_price"], 10.5)
        self.assertEqual(lines[0]["point2_date"], "2026-07-01")
        self.assertEqual(len(store.list_for_ticker("600519")), 1)

        store.delete("002440", lines[0]["id"])
        self.assertEqual(store.list_for_ticker("002440"), [])
        # Deleting from the wrong ticker must not touch another ticker's line.
        store.delete("002440", other["id"])
        self.assertEqual(len(store.list_for_ticker("600519")), 1)

    def test_lines_come_back_in_creation_order(self):
        store = self.make_store()
        first = store.add(ticker="002440", point1_date="2026-01-01", point1_price=1,
                           point2_date="2026-01-05", point2_price=2)
        second = store.add(ticker="002440", point1_date="2026-02-01", point1_price=3,
                            point2_date="2026-02-05", point2_price=4)
        ids = [line["id"] for line in store.list_for_ticker("002440")]
        self.assertEqual(ids, [first["id"], second["id"]])

    def test_add_defaults_color_width_kind_and_unlocked(self):
        store = self.make_store()
        line = store.add(ticker="002440", point1_date="2026-01-01", point1_price=1,
                          point2_date="2026-01-05", point2_price=2)
        self.assertEqual(line["color"], "#f8b84e")
        self.assertEqual(line["width"], 2)
        self.assertFalse(line["locked"])
        self.assertEqual(line["kind"], "trend")

    def test_add_can_create_a_horizontal_line(self):
        store = self.make_store()
        line = store.add(ticker="002440", point1_date="2026-01-01", point1_price=12.5,
                          point2_date="2026-01-01", point2_price=12.5, kind="horizontal")
        self.assertEqual(line["kind"], "horizontal")
        self.assertEqual(store.list_for_ticker("002440")[0]["kind"], "horizontal")

    def test_add_rejects_unknown_kind(self):
        store = self.make_store()
        with self.assertRaises(ValueError):
            store.add(ticker="002440", point1_date="2026-01-01", point1_price=1,
                      point2_date="2026-01-05", point2_price=2, kind="diagonal")

    def test_add_can_create_a_note_with_text(self):
        store = self.make_store()
        line = store.add(ticker="002440", point1_date="2026-01-01", point1_price=12.5,
                          point2_date="2026-01-01", point2_price=12.5, kind="note", text="放量突破")
        self.assertEqual(line["kind"], "note")
        self.assertEqual(line["text"], "放量突破")
        self.assertEqual(store.list_for_ticker("002440")[0]["text"], "放量突破")

    def test_add_defaults_text_to_empty_string(self):
        store = self.make_store()
        line = store.add(ticker="002440", point1_date="2026-01-01", point1_price=1,
                          point2_date="2026-01-05", point2_price=2)
        self.assertEqual(line["text"], "")

    def test_update_can_edit_note_text(self):
        store = self.make_store()
        line = store.add(ticker="002440", point1_date="2026-01-01", point1_price=12.5,
                          point2_date="2026-01-01", point2_price=12.5, kind="note", text="观察")
        edited = store.update("002440", line["id"], text="确认突破")
        self.assertEqual(edited["text"], "确认突破")

    def test_update_can_move_endpoints_restyle_and_lock(self):
        store = self.make_store()
        line = store.add(ticker="002440", point1_date="2026-01-01", point1_price=1,
                          point2_date="2026-01-05", point2_price=2)

        moved = store.update("002440", line["id"], point2_date="2026-01-06", point2_price=2.5)
        self.assertEqual(moved["point2_date"], "2026-01-06")
        self.assertEqual(moved["point2_price"], 2.5)
        # Untouched fields survive a partial update.
        self.assertEqual(moved["point1_date"], "2026-01-01")

        restyled = store.update("002440", line["id"], color="#36b37e", width=4)
        self.assertEqual(restyled["color"], "#36b37e")
        self.assertEqual(restyled["width"], 4)

        locked = store.update("002440", line["id"], locked=True)
        self.assertTrue(locked["locked"])

    def test_update_rejects_unknown_fields(self):
        store = self.make_store()
        line = store.add(ticker="002440", point1_date="2026-01-01", point1_price=1,
                          point2_date="2026-01-05", point2_price=2)
        with self.assertRaises(ValueError):
            store.update("002440", line["id"], stray_field="nope")

    def test_update_on_missing_line_returns_none(self):
        store = self.make_store()
        self.assertIsNone(store.update("002440", "does-not-exist", color="#ffffff"))

    def test_add_can_create_a_channel_with_a_third_and_fourth_point(self):
        store = self.make_store()
        line = store.add(ticker="002440", point1_date="2026-01-01", point1_price=10,
                          point2_date="2026-02-01", point2_price=12, kind="channel",
                          point3_date="2026-01-01", point3_price=8,
                          point4_date="2026-02-01", point4_price=10)
        self.assertEqual(line["kind"], "channel")
        self.assertEqual(line["point3_date"], "2026-01-01")
        self.assertEqual(line["point3_price"], 8)
        self.assertEqual(line["point4_date"], "2026-02-01")
        self.assertEqual(line["point4_price"], 10)
        stored = store.list_for_ticker("002440")[0]
        self.assertEqual(stored["point3_price"], 8)
        self.assertEqual(stored["point4_price"], 10)

    def test_add_without_point3_or_point4_defaults_to_none(self):
        store = self.make_store()
        line = store.add(ticker="002440", point1_date="2026-01-01", point1_price=1,
                          point2_date="2026-01-05", point2_price=2)
        self.assertIsNone(line["point3_date"])
        self.assertIsNone(line["point3_price"])
        self.assertIsNone(line["point4_date"])
        self.assertIsNone(line["point4_price"])

    def test_update_can_move_the_third_and_fourth_point_independently(self):
        store = self.make_store()
        line = store.add(ticker="002440", point1_date="2026-01-01", point1_price=10,
                          point2_date="2026-02-01", point2_price=12, kind="channel",
                          point3_date="2026-01-01", point3_price=8,
                          point4_date="2026-02-01", point4_price=10)
        moved = store.update("002440", line["id"], point3_date="2026-01-02", point3_price=7.5)
        self.assertEqual(moved["point3_date"], "2026-01-02")
        self.assertEqual(moved["point3_price"], 7.5)
        # Point4 is untouched by a point3-only update — the two boundary
        # corners can drift out of parallel independently of one another.
        self.assertEqual(moved["point4_date"], "2026-02-01")
        self.assertEqual(moved["point4_price"], 10)

        moved_again = store.update("002440", line["id"], point4_date="2026-02-02", point4_price=9.5)
        self.assertEqual(moved_again["point4_date"], "2026-02-02")
        self.assertEqual(moved_again["point4_price"], 9.5)


    def test_created_at_is_returned_in_beijing_time(self):
        store = self.make_store()
        added = store.add(ticker="002440", point1_date="2026-06-01", point1_price=10.5,
                          point2_date="2026-06-01", point2_price=10.5, kind="horizontal")
        self.assertTrue(added["created_at"].endswith("+08:00"))
        listed = store.list_for_ticker("002440")[0]
        self.assertEqual(listed["created_at"], added["created_at"])
        self.assertEqual(store.get("002440", added["id"])["created_at"], added["created_at"])
        # Editing a drawing must not move its creation time.
        updated = store.update("002440", added["id"], color="#42d6c7")
        self.assertEqual(updated["created_at"], added["created_at"])

    def test_legacy_created_at_rows_convert_by_their_original_zone(self):
        from datetime import datetime
        from app.services.chart_annotation_store import _created_at_iso
        # Written on the VPS (stored as UTC wall time).
        self.assertEqual(_created_at_iso(datetime(2026, 11, 20, 17, 52, 56)), "2026-11-21T01:52:56+08:00")
        # Written on the Mac before the VPS existed (America/Vancouver, PDT in August).
        self.assertEqual(_created_at_iso(datetime(2026, 8, 16, 10, 41, 52)), "2026-08-17T01:41:52+08:00")
        self.assertIsNone(_created_at_iso(None))


if __name__ == "__main__":
    unittest.main()
