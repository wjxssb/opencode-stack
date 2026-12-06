from __future__ import annotations

import unittest

from eval.metrics import ErrorRate, TermRecall, contains_exact, contains_term, edit_counts, error_rate
from eval.normalize import en_number, normalize, tokens_char, tokens_mixed, tokens_word, zh_integer, zh_number


class NormalizeTest(unittest.TestCase):
    def test_punctuation_case_and_width(self) -> None:
        self.assertEqual(normalize("你好，世界！"), "你 好 世 界")
        self.assertEqual(normalize("Hello, World."), "hello world")
        self.assertEqual(normalize("ＡＢＣ　ｄｅｆ"), "abc def")
        self.assertEqual(normalize("“引号”——破折号…"), "引 号 破 折 号")
        self.assertEqual(normalize("  多  余   空格 "), "多 余 空 格")
        self.assertEqual(normalize(""), "")

    def test_mixed_script_is_split_at_script_changes(self) -> None:
        self.assertEqual(normalize("把media-analysis的模型换到Debian上"), "把 media analysis 的 模 型 换 到 debian 上")
        self.assertEqual(tokens_mixed("我用 tmux 开了三个window"), ["我", "用", "tmux", "开", "了", "三", "个", "window"])
        self.assertEqual(tokens_char("我用 tmux"), list("我用tmux"))
        self.assertEqual(tokens_word("It's a don't-care."), ["it's", "a", "don't", "care"])

    def test_apostrophes(self) -> None:
        self.assertEqual(normalize("don’t ‘quote’ rock 'n' roll"), "don't quote rock n roll")
        self.assertEqual(normalize("the dogs' bowl"), "the dogs bowl")

    def test_tags_are_removed(self) -> None:
        self.assertEqual(normalize("<|zh|><|NEUTRAL|>今天 [laughter] 不错<FIL/>"), "今 天 不 错")
        # round brackets are punctuation: a model that writes them and one that does not are equal
        self.assertEqual(normalize("神经系统（由脑、脊髓组成）的疾病"), normalize("神经系统由脑脊髓组成的疾病"))
        self.assertEqual(normalize("the team (Larson, 1989)"), "the team larson one thousand nine hundred eighty nine")
        self.assertEqual(normalize("language Chinese<asr_text>你好"), "language chinese 你 好")

    def test_chinese_numbers(self) -> None:
        cases = {0: "零", 7: "七", 10: "十", 12: "十二", 20: "二十", 105: "一百零五", 110: "一百一十", 1000: "一千",
                 1001: "一千零一", 1010: "一千零一十", 10000: "一万", 10001: "一万零一", 100000: "十万",
                 1234567: "一百二十三万四千五百六十七", 100000000: "一亿", 100100000: "一亿零一十万", 20500: "二万零五百"}
        for value, text in cases.items():
            self.assertEqual(zh_integer(value), text, value)
        self.assertEqual(zh_number("3.14"), "三点一四")
        self.assertEqual(zh_number("50%"), "百分之五十")
        self.assertEqual(zh_number("007"), "零零七")
        self.assertEqual(zh_number("1998", year=True), "一九九八")

    def test_digits_and_spelled_numbers_meet(self) -> None:
        self.assertEqual(normalize("1998年有100个人"), normalize("一九九八年有一百个人"))
        self.assertEqual(normalize("增长了3.5%"), normalize("增长了百分之三点五"))
        self.assertEqual(normalize("一共 12 个"), normalize("一共十二个"))
        self.assertEqual(normalize("in 1,250 days"), "in one thousand two hundred fifty days")
        self.assertEqual(normalize("chapter 21"), "chapter twenty one")
        self.assertEqual(en_number("0.5"), "zero point five")
        self.assertEqual(en_number("40%"), "forty percent")

    def test_numbers_inside_names_stay(self) -> None:
        self.assertEqual(normalize("Debian 的 V100 上"), "debian 的 v100 上")
        self.assertEqual(normalize("导出成mp4"), "导 出 成 mp4")
        self.assertEqual(normalize("3D 模型"), "3d 模 型")
        self.assertEqual(normalize("Core 5.53 版本"), normalize("core 五点五三版本"))

    def test_idempotent(self) -> None:
        for text in ("把 V100 换成 2 块 5070 Ti，花了3.5小时。", "It's 21 o'clock, 50% done!", "１２３ＡＢＣ"):
            once = normalize(text)
            self.assertEqual(normalize(once), once)


class MetricsTest(unittest.TestCase):
    def test_edit_counts(self) -> None:
        self.assertEqual(edit_counts(list("abc"), list("abc")), (0, 0, 0))
        self.assertEqual(edit_counts(list("abc"), list("axc")), (1, 0, 0))
        self.assertEqual(edit_counts(list("abc"), list("ac")), (0, 1, 0))
        self.assertEqual(edit_counts(list("abc"), list("abxc")), (0, 0, 1))
        self.assertEqual(edit_counts([], list("ab")), (0, 0, 2))
        self.assertEqual(edit_counts(list("ab"), []), (0, 2, 0))
        s, d, i = edit_counts("the cat sat on the mat".split(), "a cat sat mat now".split())
        self.assertEqual(s + d + i, 4)

    def test_corpus_rate_is_pooled(self) -> None:
        total = error_rate([("你好世界", "你好世界"), ("今天天气不错", "今天天汽不"), ("好", "")], tokens_char)
        self.assertEqual((total.units, total.subs, total.dels, total.ins), (11, 1, 2, 0))
        self.assertAlmostEqual(total.rate, 3 / 11)
        self.assertEqual(total.empty_hyp, 1)
        self.assertEqual(total.as_dict()["rate"], round(300 / 11, 3))

    def test_mixed_rate_counts_an_english_word_once(self) -> None:
        total = ErrorRate()
        total.add(tokens_mixed("我们用 checkpoint 恢复"), tokens_mixed("我们用 check point 恢复"))
        self.assertEqual(total.units, 6)
        self.assertEqual(total.subs + total.dels + total.ins, 2)

    def test_term_matching(self) -> None:
        self.assertTrue(contains_term("打开 open code 看看", "OpenCode"))
        self.assertTrue(contains_term("用Blender建模", "Blender"))
        self.assertTrue(contains_term("跑一下 check-point", "checkpoint"))
        self.assertFalse(contains_term("这个 tracer 不行", "trace"))
        self.assertFalse(contains_term("encore", "Core"))
        self.assertTrue(contains_term("装在 V 100 上", "V100"))
        self.assertTrue(contains_term("审查员 reviewer 说", "reviewer"))
        self.assertTrue(contains_term("用千问模型", "千问"))
        self.assertTrue(contains_exact("打开 OpenCode 看看", "OpenCode"))
        self.assertFalse(contains_exact("打开 opencode 看看", "OpenCode"))
        self.assertFalse(contains_exact("OpenCoder", "OpenCode"))

    def test_term_recall_and_false_insertions(self) -> None:
        recall = TermRecall()
        terms = ["OpenCode", "MCP", "tmux"]
        recall.add("打开 OpenCode 的 MCP", "打开 open code 的 M C P", terms)
        recall.add("在 tmux 里跑", "在 t max 里跑", terms)
        recall.add("今天不错", "今天 MCP 不错", terms)
        result = recall.as_dict()
        self.assertEqual((result["expected"], result["found"], result["false_insertions"]), (3, 2, 1))
        self.assertEqual(result["recall"], 66.67)
        self.assertEqual(result["exact_form"], 0.0)
        self.assertEqual(recall.per_term["tmux"], [1, 0])


if __name__ == "__main__":
    unittest.main()
