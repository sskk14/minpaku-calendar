"""単体テスト: python -m unittest discover -s tests"""
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
import build as b  # noqa: E402

D = date


def ics(*events):
    body = "".join(
        "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:%s\r\nDTEND;VALUE=DATE:%s\r\nSUMMARY:%s\r\nEND:VEVENT\r\n" % e for e in events)
    return "BEGIN:VCALENDAR\r\nVERSION:2.0\r\n" + body + "END:VCALENDAR\r\n"


class ParseTests(unittest.TestCase):
    def test_airbnb_reserved_and_block(self):
        text = ics(("20261205", "20261208", "Reserved"), ("20261220", "20261222", "Airbnb (Not available)"))
        ev = b.parse_ics(text, "airbnb")
        self.assertEqual([e.kind for e in ev], ["reservation", "block"])
        self.assertEqual(ev[0].start, D(2026, 12, 5))
        self.assertEqual(ev[0].end, D(2026, 12, 8))

    def test_booking_everything_is_reservation(self):
        ev = b.parse_ics(ics(("20261205", "20261207", "CLOSED - Not available")), "booking")
        self.assertEqual(ev[0].kind, "reservation")

    def test_folded_lines_cancelled_and_missing_end(self):
        text = ("BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20261201\r\nSUMMARY:Rese\r\n rved\r\nEND:VEVENT\r\n"
                "BEGIN:VEVENT\r\nDTSTART;VALUE=DATE:20261203\r\nDTEND;VALUE=DATE:20261205\r\nSTATUS:CANCELLED\r\nEND:VEVENT\r\n"
                "END:VCALENDAR\r\n")
        ev = b.parse_ics(text, "airbnb")
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0].summary, "Reserved")
        self.assertEqual(ev[0].end, D(2026, 12, 2))  # DTEND がなければ1泊

    def test_utc_datetime_converted_to_jst(self):
        self.assertEqual(b.parse_ics_date("20261205T160000Z"), D(2026, 12, 6))  # 翌日01:00(JST)


class MergeTests(unittest.TestCase):
    def test_overlap_merges_but_back_to_back_stays_separate(self):
        spans = [b.Span(D(2026, 12, 1), D(2026, 12, 4), {"airbnb"}),
                 b.Span(D(2026, 12, 1), D(2026, 12, 4), {"booking"}),  # 同じ予約が両サイトに出た場合
                 b.Span(D(2026, 12, 4), D(2026, 12, 6), {"airbnb"})]   # 当日入れ替え
        out = b.merge_overlapping(spans)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0].sources, {"airbnb", "booking"})
        self.assertEqual((out[1].start, out[1].end), (D(2026, 12, 4), D(2026, 12, 6)))

    def test_subtract_removes_echoed_blocks(self):
        res = [b.Span(D(2026, 12, 1), D(2026, 12, 4))]
        blocks = [b.Span(D(2026, 12, 1), D(2026, 12, 4), {"airbnb"}), b.Span(D(2026, 12, 3), D(2026, 12, 7), {"airbnb"})]
        out = b.subtract(blocks, res)
        self.assertEqual([(s.start, s.end) for s in out], [(D(2026, 12, 4), D(2026, 12, 7))])


class CleaningTests(unittest.TestCase):
    def test_same_day_and_next_checkin(self):
        res = [b.Span(D(2026, 12, 1), D(2026, 12, 4)), b.Span(D(2026, 12, 4), D(2026, 12, 6)),
               b.Span(D(2026, 12, 10), D(2026, 12, 12))]
        c = b.compute_cleanings("p", res)
        self.assertTrue(c[0].same_day)
        self.assertEqual(c[0].next_checkin, D(2026, 12, 4))
        self.assertFalse(c[1].same_day)
        self.assertEqual(c[1].next_checkin, D(2026, 12, 10))
        self.assertIsNone(c[2].next_checkin)

    def test_shifts_match_by_id_or_name_and_extras_created(self):
        props = [{"id": "a1", "name": "水前寺2F"}]
        warnings = []
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "shifts.csv"
            p.write_text(
                "date,property,staff,start,end,note\n"
                "# コメント行\n"
                "2026-12-04,水前寺2F,田中,10:00,13:00,布団\n"
                "2026/12/04,a1,佐藤,,,\n"
                "2026-12-20,a1,鈴木,,,大掃除\n"
                "2026-12-99,a1,誰か,,,\n"
                "2026-12-05,存在しない物件,誰か,,,\n"
                "2026-12-06,a1,,,,\n", encoding="utf-8")
            shifts = b.load_shifts(p, props, warnings)
        self.assertEqual(len(shifts), 3)
        self.assertEqual(len(warnings), 3)
        res = {"a1": [b.Span(D(2026, 12, 1), D(2026, 12, 4))]}
        cl = b.attach_shifts(b.compute_cleanings("a1", res["a1"]), shifts, res)
        self.assertEqual(len(cl), 2)
        self.assertEqual([s.staff for s in cl[0].shifts], ["田中", "佐藤"])
        self.assertTrue(cl[1].extra)
        self.assertEqual(cl[1].day, D(2026, 12, 20))


class FeedTests(unittest.TestCase):
    def test_feed_list_parsing(self):
        text = ("# コメント\nmizuzenji-2f,airbnb,https://www.airbnb.jp/calendar/ical/1.ics?s=abc,def\n"
                "mizuzenji-2f,booking,webcal://ical.booking.com/v1/export?t=x\nbad line\np2,vrbo,https://x\n")
        feeds = b.parse_feed_list(text)
        self.assertEqual(len(feeds), 2)
        self.assertTrue(feeds[0][2].endswith("s=abc,def"))  # URLにカンマがあっても欠けない
        self.assertTrue(feeds[1][2].startswith("https://"))

    def test_failed_fetch_falls_back_to_last_good(self):
        now = datetime(2026, 12, 2, 12, 0, tzinfo=timezone(timedelta(hours=9)))
        good = ics(("20261205", "20261207", "Reserved"))
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            ev, st = b.collect([("p", "airbnb", "https://x")], state, now, fetcher=lambda u: good)
            self.assertEqual(st[0]["status"], "ok")
            self.assertEqual(len(ev["p"]), 1)

            def boom(u):
                raise RuntimeError("down")
            ev, st = b.collect([("p", "airbnb", "https://x")], state, now + timedelta(hours=1), fetcher=boom)
            self.assertEqual(st[0]["status"], "stale")
            self.assertEqual(len(ev["p"]), 1)
            self.assertEqual(st[0]["last_ok"], now.isoformat())

            ev, st = b.collect([("q", "booking", "https://y")], state, now, fetcher=boom)
            self.assertEqual(st[0]["status"], "failed")
            self.assertNotIn("q", ev)
            self.assertNotIn("https", str(st))  # 秘密のURLを状態に残さない


class IcsOutputTests(unittest.TestCase):
    def test_fold_keeps_multibyte_chars_and_limit(self):
        line = "SUMMARY:" + "清掃水前寺" * 20
        folded = b.fold(line)
        for part in folded.split("\r\n"):
            self.assertLessEqual(len(part.encode("utf-8")), 75)
        self.assertEqual("".join(p[1:] if i else p for i, p in enumerate(folded.split("\r\n"))), line)

    def test_make_ics_roundtrip(self):
        now = datetime(2026, 12, 2, 12, 0, tzinfo=b.JST)
        items = [{"uid": "a", "summary": "水前寺2F 予約", "start": D(2026, 12, 5), "end": D(2026, 12, 8), "description": "経由: Airbnb"},
                 {"uid": "b", "summary": "清掃 水前寺2F(田中)", "start": D(2026, 12, 8), "end": D(2026, 12, 9),
                  "start_time": "10:00", "end_time": "13:00"}]
        text = b.make_ics("テスト", items, now)
        self.assertIn("DTSTART;VALUE=DATE:20261205", text)
        self.assertIn("DTSTART:20261208T010000Z", text)  # 10:00 JST = 01:00 UTC
        self.assertTrue(text.startswith("BEGIN:VCALENDAR\r\n"))
        self.assertTrue(text.endswith("END:VCALENDAR\r\n"))
        back = b.parse_ics(text, "airbnb")
        self.assertEqual(len(back), 2)
        self.assertEqual((back[0].start, back[0].end), (D(2026, 12, 5), D(2026, 12, 8)))


if __name__ == "__main__":
    unittest.main()
