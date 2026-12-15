from __future__ import annotations

import unittest

import fitz

from app.services.pdf_render import MARGIN_Y_PX, _trim_to_content


def _pdf(page_heights: list[float], text_at: float = 300) -> bytes:
    doc = fitz.open()
    for height in page_heights:
        page = doc.new_page(width=595, height=height)
        page.insert_text((40, 60), "报告标题", fontname="china-s")
        page.insert_text((40, text_at), "页脚 · 仅供复盘研究", fontname="china-s")
    return doc.tobytes()


class TrimToContentTests(unittest.TestCase):
    """The PDF is first printed with generous extra height (so print layout
    running taller than the screen measurement never spills a footer onto a
    blank second page), then trimmed back to the real content."""

    def test_trims_to_last_text_plus_tail_and_margin(self):
        trimmed = fitz.open(stream=_trim_to_content(_pdf([2000]), tail_px=10), filetype="pdf")
        self.assertEqual(len(trimmed), 1)
        page = trimmed[0]
        last_text = max(word[3] for word in page.get_text("words"))
        expected = last_text + (10 + MARGIN_Y_PX) * 72 / 96
        self.assertAlmostEqual(page.rect.height, expected, delta=1)
        self.assertLess(page.rect.height, 400)
        # Top content is kept, not the bottom of the old page.
        self.assertTrue(any("报告标题" in word[4] for word in page.get_text("words")))

    def test_never_grows_the_page(self):
        trimmed = fitz.open(stream=_trim_to_content(_pdf([320], text_at=310), tail_px=200), filetype="pdf")
        self.assertAlmostEqual(trimmed[0].rect.height, 320, delta=0.5)

    def test_multi_page_output_is_left_alone(self):
        original = _pdf([800, 800])
        self.assertEqual(_trim_to_content(original, tail_px=0), original)


if __name__ == "__main__":
    unittest.main()
