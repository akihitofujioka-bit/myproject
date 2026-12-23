"""間にあった臨時会の結果を、審議ページ（審議したこと・議案と賛否）に入れるテスト。名前と内容はすべて架空。"""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import docx_out as dx  # noqa: E402
import edition  # noqa: E402
import items  # noqa: E402
import layout  # noqa: E402
import samples  # noqa: E402
import templates  # noqa: E402
import votes_xlsx  # noqa: E402
from grid import Geometry  # noqa: E402
from settings import Settings  # noqa: E402
from test_votes_xlsx import add_rows  # noqa: E402



def _vote(title, meeting="", kind="補正予算"):
    value = {"kind": kind, "title": title, "result": "可決",
             "marks": {name: "○" for name in samples.SAMPLE_MEMBERS}}
    if meeting:
        value["meeting"] = meeting
    return value


class ExcelTest(unittest.TestCase):
    def test_rinji_row_starts_second_table(self):
        members = ["見本 太郎", "見本 花子", "見本 次郎"]
        with tempfile.TemporaryDirectory() as folder:
            path = votes_xlsx.make_template(Path(folder) / "賛否.xlsx", members, "見本 花子")
            add_rows(path, [
                ["条例", "議案第1号", "架空条例", "可決", "○", "", "○"],
                [],
                ["第１回臨時会議案と賛否（11月5日）"],
                ["区分", "議案番号", "件名", "議決結果"] + members,
                ["補正予算", "議案第9号", "架空補正", "可決", "○", "", "●"],
            ])
            votes, counts, warnings = votes_xlsx.read_votes(path, members, "見本 花子")
        self.assertEqual([v["title"] for v in votes], ["議案第1号　架空条例", "議案第9号　架空補正"])
        self.assertNotIn("meeting", votes[0])
        self.assertEqual(votes[1]["meeting"], "第１回臨時会（11月5日）")
        self.assertEqual(votes[1]["kind"], "補正予算")
        self.assertEqual(counts, [{"kind": "条例", "count": 1}])   # まとめ文の件数は定例会だけ
        self.assertEqual(warnings, [])

    def test_layout_like_town_office(self):
        # 区分の列に「第3回臨時会（令和８年１０月２１日）」と書き、見出しは書き直さない形
        members = ["見本 太郎", "見本 花子"]
        with tempfile.TemporaryDirectory() as folder:
            path = votes_xlsx.make_template(Path(folder) / "賛否.xlsx", members, "見本 花子")
            add_rows(path, [
                ["議案", "", "架空条例の一部改正　他4件", "可決", "○", ""],
                ["補正予算", "", "一般会計、架空事業会計", "可決", "○", ""],
                ["第3回臨時会（令和８年１０月２１日）"],
                ["その他", "", "架空工事請負契約の締結について他１件", "可決", "○", ""],
            ])
            votes, counts, warnings = votes_xlsx.read_votes(path, members, "見本 花子")
        self.assertEqual(len(votes), 3)
        self.assertEqual(votes[2]["meeting"], "第3回臨時会（令和８年１０月２１日）")
        self.assertEqual(counts, [{"kind": "議案", "count": 5}, {"kind": "補正予算", "count": 1}])
        self.assertEqual(templates.rinji_summary(votes), "第３回臨時会では、その他２件の計２件が決まった。")
        self.assertEqual(warnings, [])

    def test_rinji_row_with_marks_or_result_still_splits(self):
        # 臨時会の行の議員の列や議決結果に何か入っていても、件名が空なら会議の区切りとみなす
        members = ["見本 太郎", "見本 花子"]
        with tempfile.TemporaryDirectory() as folder:
            path = votes_xlsx.make_template(Path(folder) / "賛否.xlsx", members, "見本 花子")
            add_rows(path, [
                ["議案", "", "架空条例", "可決", "○", ""],
                ["第3回臨時会（令和８年１０月２１日）", "", "", "可決", "○", "議長"],
                ["その他", "", "架空契約", "可決", "○", ""],
            ])
            votes, _counts, _warnings = votes_xlsx.read_votes(path, members, "見本 花子")
        self.assertEqual([v.get("meeting", "") for v in votes], ["", "第3回臨時会（令和８年１０月２１日）"])

    def test_bill_count_reads_other_items(self):
        for title, count in (("架空", 1), ("架空　他4件", 5), ("架空他１件", 2), ("架空 他十二件", 13),
                             ("架空他三件", 4), ("他4件の架空", 1)):
            self.assertEqual(votes_xlsx.bill_count(title), count, title)

    def test_vote_counts_skip_rinji(self):
        votes = [_vote("ア", kind="条例"), _vote("イ", "第１回臨時会")]
        self.assertEqual(edition.vote_counts(votes), [{"kind": "条例", "count": 1}])

    def test_bill_title_with_rinji_word_is_not_a_marker(self):
        self.assertIsNone(votes_xlsx._meeting_row({2: "臨時会の招集について", 4: "○"}, [4], 3))


class PageTest(unittest.TestCase):
    def setUp(self):
        self.issue = layout.Issue(204, 1, "令和９年１月３１日")
        self.plan = layout.make_plan(self.issue)
        self.settings = Settings(samples.SAMPLE_MEMBERS, samples.SAMPLE_MEMBERS[0], "見本委員会")
        self.g = Geometry()

    def build(self, votes, bills=()):
        data = {"shingi": {"counts": edition.vote_counts(votes), "bills": list(bills)}, "votes": votes}
        form = items.shingi_form(data, self.issue)
        return templates.build(layout.SHINGI, form, self.issue, self.plan, self.settings, self.g)

    def test_two_tables_with_titles_and_summary(self):
        votes = [_vote("架空条例", kind="条例"), _vote("架空補正", "第１回臨時会（11月5日）")]
        result = self.build(votes)
        tables = [x for x in result.page.items if isinstance(x, dx.Table)]
        self.assertEqual([t.name for t in tables], ["賛否表", "賛否表2"])
        self.assertEqual(len(tables[0].rows), 2)
        self.assertEqual(len(tables[1].rows), 2)
        self.assertLess(tables[0].box.y + tables[0].box.h, tables[1].box.y + 0.01)
        named = {getattr(x, "name", ""): x for x in result.page.items}
        self.assertIn("第４回定例会", "".join(named["賛否表見出し"].lines))
        self.assertEqual("".join(named["賛否表見出し2"].lines), "第１回臨時会議案と賛否（１１月５日）")
        summary = "".join(named["まとめ文"].lines)
        self.assertIn("条例１件の計１件", summary)
        self.assertIn("また、第１回臨時会では、補正予算１件の計１件が決まった。", summary)
        self.assertFalse([w for w in result.warnings if "あふれ" in w or "入りません" in w], result.warnings)

    def test_without_rinji_page_is_unchanged(self):
        result = self.build([_vote("架空条例", kind="条例")])
        self.assertEqual([x.name for x in result.page.items if isinstance(x, dx.Table)], ["賛否表"])
        self.assertNotIn("また", "".join(next(x for x in result.page.items
                                              if getattr(x, "name", "") == "まとめ文").lines))

    def test_short_dan_above_tables_is_used(self):
        # 賛否表の上に段の途中まで空いていれば、短い段として本文を入れる（見出しと重ならない）
        votes = [_vote(f"架空{i}", kind="条例") for i in range(5)]
        bills = [{"kind": "条例", "title": f"架空条例{i}", "questions": items.parse_bulk(
            "\n".join(f"問　{'架空の質問' * 6}\n答　{'架空の答弁' * 6}" for _ in range(2)))["questions"]}
                 for i in range(8)]
        result = self.build(votes, bills)
        short = [x for x in result.page.items if isinstance(x, dx.TextBox) and x.vertical
                 and x.box.h < self.g.dan_h_pt - 1]
        self.assertTrue(short)
        title = next(x for x in result.page.items if getattr(x, "name", "") == "賛否表見出し")
        for item in short:
            self.assertLessEqual(item.box.y + item.box.h, title.box.y)
            self.assertTrue(all(len(line) * item.pt <= item.box.h + 0.01 for line in item.lines))
        self.assertFalse([w for w in result.warnings if "あふれ" in w])

    def test_narrow_space_extends_dan_above(self):
        # 短い段にするには狭い（1 行 6 字未満）ときは、上の段を伸ばして使う
        votes = [_vote(f"架空{i}", kind="条例") for i in range(4)] + [_vote("臨", "第１回臨時会")]
        bills = [{"kind": "条例", "title": f"架空条例{i}", "questions": items.parse_bulk(
            "\n".join(f"問　{'架空の質問' * 6}\n答　{'架空の答弁' * 6}" for _ in range(2)))["questions"]}
                 for i in range(8)]
        result = self.build(votes, bills)
        longer = [x for x in result.page.items if isinstance(x, dx.TextBox) and x.vertical
                  and x.box.h > self.g.dan_h_pt + 1]
        self.assertTrue(longer)
        title = next(x for x in result.page.items if getattr(x, "name", "") == "賛否表見出し")
        for item in longer:
            self.assertLessEqual(item.box.y + item.box.h, title.box.y)
            self.assertTrue(all(len(line) * item.pt <= item.box.h + 0.01 for line in item.lines))

    def test_rinji_heading_before_rinji_bills(self):
        bills = [{"title": "架空条例", "kind": "条例"},
                 {"title": "架空補正", "kind": "補正予算", "meeting": "第１回臨時会"},
                 {"title": "架空補正２", "kind": "補正予算", "meeting": "第１回臨時会"}]
        lines = items.shingi_bill_lines(bills)
        self.assertEqual(lines[1][0], "【会議】第１回臨時会")
        self.assertNotIn("【会議】第１回臨時会", lines[2])
        result = self.build([], bills)
        heading = [p for p in result.placements if p.part.reason == "【会議】の印"]
        self.assertEqual([p.part.text for p in heading], ["第１回臨時会"])


class SaveKeepsMeetingTest(unittest.TestCase):
    def test_build_votes_keeps_meeting(self):
        votes = items.build_votes([_vote("ア"), _vote("イ", "第3回臨時会")], samples.SAMPLE_MEMBERS)
        self.assertEqual([v.get("meeting", "") for v in votes], ["", "第3回臨時会"])

    def test_two_tables_after_import_and_save(self):
        # 取り込んで保存したあとの紙面でも、賛否表が定例会と臨時会の 2 つに分かれる（役場で分かれなかった不具合）
        with tempfile.TemporaryDirectory() as folder:
            work = edition.Edition.create(Path(folder) / "号", layout.Issue(998, 1, "令和9年1月31日"))
            work.save_settings(samples.SAMPLE_MEMBERS, samples.SAMPLE_MEMBERS[0])
            path = votes_xlsx.make_template(Path(folder) / "賛否.xlsx", samples.SAMPLE_MEMBERS,
                                            samples.SAMPLE_MEMBERS[0])
            add_rows(path, [["議案", "", "架空条例　他4件", "可決"] + ["○"] * len(samples.SAMPLE_MEMBERS),
                            ["第3回臨時会（令和８年１０月２１日）"],
                            ["その他", "", "架空契約他１件", "可決"] + ["○"] * len(samples.SAMPLE_MEMBERS)])
            data = work.item_data()
            work.import_votes(path, data)
            page = next(p for p in work.pages if p["section"] == layout.SHINGI)
            result = work.compose(page["no"])
            names = [x.name for x in result.page.items if isinstance(x, dx.Table)]
        self.assertEqual(names, ["賛否表", "賛否表2"])


class QaNoteTest(unittest.TestCase):
    def test_qa_text_without_marks_stays_in_qa(self):
        from test_app_start import _load_app
        app_module = _load_app()
        fake = type("Fake", (), {})()
        bill = {"title": "架空", "description": "架空の質疑の文。\n架空の質疑の続き。",   # 前の作りで説明へ写った分
                "qa_bulk": "架空の質疑の文。\n架空の質疑の続き。"}
        fake.data = {"shingi": {"bills": [bill]}, "questions": []}
        app_module.App._prepare_nested(fake)
        self.assertEqual(bill["description"], "")
        self.assertEqual(bill["qa_note"], "架空の質疑の文。\n架空の質疑の続き。")
        lines = items.shingi_bill_lines([bill])[0]
        self.assertEqual(lines[1:], ["質疑", "架空の質疑の文。", "架空の質疑の続き。"])
        app_module.App._prepare_nested(fake)   # もう一度保存しても説明へ写らない
        self.assertEqual(bill["description"], "")


class AppIndexTest(unittest.TestCase):
    def test_table_row_maps_to_vote(self):
        import importlib.machinery
        import importlib.util
        loader = importlib.machinery.SourceFileLoader("gikai_app_rinji", str(HERE.parent / "app.pyw"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        app = importlib.util.module_from_spec(spec)
        loader.exec_module(app)
        votes = [_vote("ア"), _vote("イ", "第１回臨時会"), _vote("ウ"), _vote("エ", "第１回臨時会")]
        self.assertEqual(app._vote_index(votes, "賛否表", 2), 2)
        self.assertEqual(app._vote_index(votes, "賛否表2", 1), 1)
        self.assertEqual(app._vote_index(votes, "賛否表2", 2), 3)
        self.assertIsNone(app._vote_index(votes, "賛否表2", 3))
        self.assertIsNone(app._vote_index(votes, "賛否表", 0))


class ConfirmTableTest(unittest.TestCase):
    """議案と賛否の手順の確認の表に、臨時会の帯が入る（窓は画面に出さない）。"""

    def test_band_before_rinji_rows(self):
        try:
            import tkinter as tk
            root = tk.Tk()
        except Exception:
            self.skipTest("画面を出せない環境です")
        root.withdraw()
        from test_app_start import _load_app
        app_module = _load_app()
        saved_argv = sys.argv
        sys.argv = ["app.pyw"]
        try:
            with tempfile.TemporaryDirectory() as folder:
                app_module.RESUME_PATH = Path(folder) / "前回の続き.json"
                app = app_module.App(root)
                app.work = edition.Edition.create(Path(folder) / "号", layout.Issue(998, 1, "令和9年1月31日"))
                app.work.save_settings(samples.SAMPLE_MEMBERS, samples.SAMPLE_MEMBERS[0])
                app.data = app.work.item_data()
                frame = tk.Frame(root)
                app._votes_table(frame, [_vote("ア"), _vote("イ", "第3回臨時会")])
                canvas = frame.winfo_children()[0]
                texts = [canvas.itemcget(item, "text") for item in canvas.find_all()
                         if canvas.type(item) == "text"]
                self.assertTrue(any("第3回臨時会" in text for text in texts), texts)
        finally:
            sys.argv = saved_argv
            root.destroy()


if __name__ == "__main__":
    unittest.main()
