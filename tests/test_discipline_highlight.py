from __future__ import annotations

import unittest

from app.main import _highlight_rule_filter


class RuleHighlightTests(unittest.TestCase):
    def keys(self, text: str) -> list[str]:
        html = str(_highlight_rule_filter(text))
        return [part.split("</em>")[0] for part in html.split('<em class="rule-key">')[1:]]

    def test_numbers_times_indicators_and_amounts_are_marked(self):
        self.assertEqual(self.keys("止损：二进三类-3%，其他类-5%"), ["-3%", "-5%"])
        self.assertEqual(self.keys("浮盈达到+5%，盘中碰到即卖出一半"), ["+5%"])
        self.assertEqual(self.keys("（9:30-9:35不下单），至少观察20分钟；14:45之后"), ["9:30-9:35", "20分钟", "14:45"])
        self.assertEqual(self.keys("跌破EMA5清仓，站上MA20"), ["EMA5", "MA20"])
        self.assertEqual(self.keys("参考¥8,000-10,000左右"), ["¥8,000-10,000"])
        self.assertEqual(self.keys("计划外的股票不操作"), [])

    def test_rule_text_is_escaped(self):
        html = str(_highlight_rule_filter("<b>x</b> 3%"))
        self.assertTrue(html.startswith("&lt;b&gt;x&lt;/b&gt; "))


class DisciplineGroupTests(unittest.TestCase):
    def test_topic_prefix_groups_rules_in_first_seen_order_with_overall_numbers(self):
        import tempfile
        from pathlib import Path

        from app.services.plan_store import DailyPlanStore
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "data.duckdb")
            store.save_discipline_reminders(
                callout_headline="空仓也是交易", callout_subtext="",
                rules_text="选股｜只做计划内\n止损与止盈｜止损 -5%\n没有主题的一条\n选股|多头排列\n",
            )
            view = store.get_discipline_reminders()
        self.assertEqual(view["rules"], ["只做计划内", "止损 -5%", "没有主题的一条", "多头排列"])
        self.assertEqual(
            [(group["name"], [(rule["index"], rule["text"]) for rule in group["rules"]]) for group in view["groups"]],
            [("选股", [(1, "只做计划内"), (4, "多头排列")]), ("止损与止盈", [(2, "止损 -5%")]), ("其他", [(3, "没有主题的一条")])],
        )

    def test_no_topics_at_all_is_one_unnamed_card(self):
        import tempfile
        from pathlib import Path

        from app.services.plan_store import DailyPlanStore
        with tempfile.TemporaryDirectory() as directory:
            store = DailyPlanStore(Path(directory) / "data.duckdb")
            store.save_discipline_reminders(callout_headline="h", callout_subtext="", rules_text="一\n二")
            groups = store.get_discipline_reminders()["groups"]
        self.assertEqual([(group["name"], len(group["rules"])) for group in groups], [("", 2)])


if __name__ == "__main__":
    unittest.main()
