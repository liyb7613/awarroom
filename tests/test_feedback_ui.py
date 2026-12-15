import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


class FeedbackUiConventionTests(unittest.TestCase):
    def test_shared_panel_feedback_keeps_safe_inset(self):
        css = (ROOT / "app/static/app.css").read_text(encoding="utf-8")
        self.assertIn(
            ".feedback-message { margin: 14px 14px 10px;",
            css,
        )
        self.assertIn(".feedback-message.page-feedback { margin: 0; }", css)

    def test_feedback_templates_use_shared_component(self):
        template_paths = [
            "app/templates/portfolio.html",
            "app/templates/partials/intraday_records.html",
            "app/templates/partials/session_review.html",
            "app/templates/partials/portfolio_settings.html",
            "app/templates/partials/today_holdings.html",
            "app/templates/partials/opening_position_settings.html",
        ]
        combined = "\n".join(
            (ROOT / path).read_text(encoding="utf-8") for path in template_paths
        )
        self.assertNotIn("intraday-feedback", combined)
        self.assertGreaterEqual(combined.count('class="feedback-message'), 12)

    def test_manual_trade_entry_is_a_collapsed_low_frequency_tool(self):
        template = (ROOT / "app/templates/portfolio.html").read_text(encoding="utf-8")
        self.assertIn('<details id="manual-trade"', template)
        self.assertIn("补录一笔成交", template)
        self.assertIn("portfolio-trade-form", template)
        self.assertNotIn("<h2>登记逐笔成交</h2>", template)


if __name__ == "__main__":
    unittest.main()
