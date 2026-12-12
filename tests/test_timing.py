"""Sound-effect timing tests: mark parsing, Polly word-mark alignment,
split-invariant JSON-Lines decoding, re-record semantics and HTTP routes."""

import json
import random
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from radio_play.parser import PlayParseError, PlayStreamParser
from radio_play.session import Session, SessionError
from radio_play.store import align_marks
from radio_play.timing import JsonLinesDecoder, TimingError
from radio_play.config import normalize_config
from radio_play.server import RadioPlayHandler, RadioServer
from radio_play.session import SessionManager


# ---------------------------------------------------------------------------
# helpers
# ---------------------------------------------------------------------------

class RecordingSink:
    def __init__(self):
        self.lines = []
        self.errors = []

    def on_line_start(self, role):
        return len(self.lines) + 1

    def on_line_closed(self, seq, role, text, marks):
        self.lines.append((seq, role, text, marks))


def make_session(roles=None, voices=None, tmpdir=None):
    cfg = normalize_config({
        "voices": voices or ["v1", "v2"],
        "roles": roles or ["甲"],
    })
    tmpdir = tmpdir or tempfile.mkdtemp(prefix="rp-timing-")
    return Session("t", cfg, Path(tmpdir) / "t.db")


def feed_xml(session, xml, scheme="whole"):
    data = xml.encode("utf-8")
    if scheme == "whole":
        session.feed(data)
    elif scheme == "bytewise":
        for b in data:
            session.feed(bytes([b]))
    else:
        size = int(scheme.split("-")[1])
        for i in range(0, len(data), size):
            session.feed(data[i:i + size])
    session.finish()


# A two-line play.  Line 1: 甲乙开 <mark 关门/> 门。 (关门 => "close the door")
# byte layout of line 1 text (decoded) "甲乙开门。" is computed below.
PLAY = (
    '<play>'
    '<line role="甲">甲乙开<mark name="关门"/>门。</line>'
    '<line role="甲">第二句<mark name="音乐起"/><mark name="关门"/>。</line>'
    '</play>'
)


def word_records_for(text, times, values=None):
    """Build Polly word records covering ``text`` with the given byte ranges.

    ``times`` is a list of (start_byte, end_byte, time_ms); the value is the
    exact UTF-8 slice, as the contract requires.
    """
    b = text.encode("utf-8")
    out = []
    for start, end, t in times:
        value = b[start:end].decode("utf-8")
        out.append({"type": "word", "time": t, "start": start,
                    "end": end, "value": value})
    return out


def jsonl(records):
    return "".join(json.dumps(r, ensure_ascii=False) + "\n"
                   for r in records).encode("utf-8")


def split_schemes(data, seed=1):
    """Yield several (name, list_of_chunks) splittings of ``data``."""
    yield "whole", [data]
    yield "bytewise", [bytes([b]) for b in data]
    for size in range(1, 9):
        yield f"fixed-{size}", [data[i:i + size]
                               for i in range(0, len(data), size)]
    rnd = random.Random(seed)
    cuts = {0, len(data)}
    for _ in range(40):
        cuts.add(rnd.randrange(len(data) + 1))
    cuts = sorted(cuts)
    yield "random", [data[cuts[i]:cuts[i + 1]] for i in range(len(cuts) - 1)]


# ---------------------------------------------------------------------------
# parser
# ---------------------------------------------------------------------------

class MarkParsingTests(unittest.TestCase):
    def test_marks_do_not_change_text_and_keep_offsets(self):
        sink = RecordingSink()
        p = PlayStreamParser(sink)
        p.feed(PLAY.encode("utf-8"))
        p.finish()
        self.assertEqual(sink.lines[0][2], "甲乙开门。")
        self.assertEqual(sink.lines[0][3], [("关门", 3)])
        self.assertEqual(sink.lines[1][2], "第二句。")
        self.assertEqual(sink.lines[1][3], [("音乐起", 3), ("关门", 3)])

    def test_marks_survive_any_chunking(self):
        expected = None
        data = PLAY.encode("utf-8")
        for name, chunks in split_schemes(data):
            sink = RecordingSink()
            p = PlayStreamParser(sink)
            for c in chunks:
                p.feed(c)
            p.finish()
            got = [(text, marks) for _, _, text, marks in sink.lines]
            if expected is None:
                expected = got
            self.assertEqual(got, expected, name)

    def test_entity_and_mark_interactions(self):
        xml = ('<play><line role="甲">A&amp;<mark name="x"/>B&#20013;</line></play>')
        sink = RecordingSink()
        p = PlayStreamParser(sink)
        p.feed(xml.encode())
        p.finish()
        self.assertEqual(sink.lines[0][2], "A&B中")
        # mark sits after "A&" -> character offset 2
        self.assertEqual(sink.lines[0][3], [("x", 2)])

    def test_mark_requires_name(self):
        for bad in ('<play><line role="甲">a<mark/>b</line></play>',
                    '<play><line role="甲">a<mark name=" "/>b</line></play>'):
            p = PlayStreamParser(RecordingSink())
            with self.assertRaises(PlayParseError):
                p.feed(bad.encode())

    def test_mark_may_not_contain_text_or_nesting(self):
        for bad in ('<play><line role="甲">a<mark name="x">t</mark>b</line></play>',
                    '<play><line role="甲">a<mark name="x"><b/></mark></line></play>'):
            p = PlayStreamParser(RecordingSink())
            with self.assertRaises(PlayParseError):
                p.feed(bad.encode())


# ---------------------------------------------------------------------------
# alignment maths
# ---------------------------------------------------------------------------

class AlignmentTests(unittest.TestCase):
    def test_mark_inside_word_takes_that_word_time(self):
        text = "甲乙开门。"
        # bytes: 甲=0..3 乙=3..6 开=6..9 门=9..12 。=12..15
        words = [(0, 6, 10), (6, 9, 200), (9, 15, 400)]
        aligned = align_marks(text, [("关门", 2)], words, 900)
        self.assertEqual(aligned, [{"name": "关门", "offset": 2, "time": 200}])

    def test_mark_between_words_takes_next_word(self):
        text = "ab cd"
        words = [(0, 2, 50), (3, 5, 150)]  # space at byte 2
        aligned = align_marks(text, [("x", 2)], words, 500)
        self.assertEqual(aligned[0]["time"], 150)

    def test_mark_after_last_word_takes_duration(self):
        text = "ab "
        words = [(0, 2, 50)]
        aligned = align_marks(text, [("end", 3)], words, 700)
        self.assertEqual(aligned[0]["time"], 700)

    def test_mark_at_word_end_uses_next_word(self):
        text = "abcd"
        words = [(0, 2, 10), (2, 4, 20)]
        aligned = align_marks(text, [("m", 2)], words, 100)
        self.assertEqual(aligned[0]["time"], 20)

    def test_multibyte_offsets(self):
        text = "中文。"
        words = [(0, 3, 1), (3, 9, 2)]  # 中 | 文。
        aligned = align_marks(text, [("a", 0), ("b", 1), ("c", 2)],
                              words, 99)
        self.assertEqual([m["time"] for m in aligned], [1, 2, 2])


# ---------------------------------------------------------------------------
# JSON Lines decoder
# ---------------------------------------------------------------------------

class DecoderTests(unittest.TestCase):
    def records(self):
        return [
            {"type": "word", "time": 0, "start": 0, "end": 3,
             "value": "甲"},
            {"type": "word", "time": 100, "start": 3, "end": 6,
             "value": "乙"},
            {"type": "duration", "duration": 500},
        ]

    def decode_with(self, chunks):
        words, durations = [], []

        def on_word(start, end, value, t, seq):
            words.append((start, end, value, t, seq))

        def on_duration(ms, seq):
            durations.append((ms, seq))

        dec = JsonLinesDecoder(on_word, on_duration)
        for c in chunks:
            dec.feed(c)
        dec.finish()
        return words, durations

    def test_split_invariance(self):
        data = jsonl(self.records())
        expected = self.decode_with([data])
        for name, chunks in split_schemes(data):
            self.assertEqual(self.decode_with(chunks), expected, name)

    def test_crlf_and_blank_lines_and_no_trailing_newline(self):
        data = (b'{"type":"word","time":1,"start":0,"end":3,"value":"\xe7\x94\xb2"}'
                b'\r\n\r\n'
                b'{"type":"duration","duration":9}')
        words, durations = self.decode_with([data])
        self.assertEqual(len(words), 1)
        self.assertEqual(durations, [(9, None)])

    def test_infer_type_and_seq_check(self):
        words, durations = self.decode_with(
            [b'{"time":1,"start":0,"end":3,"value":"\xe7\x94\xb2","seq":2}\n'])
        self.assertEqual(words[0][4], 2)

    def test_bad_records_raise(self):
        cases = [
            b'not json\n',
            b'{"type":"word","time":1,"start":0,"end":3}\n',        # no value
            b'{"type":"word","time":-1,"start":0,"end":3,"value":"a"}\n',
            b'{"type":"word","time":1,"start":5,"end":2,"value":"a"}\n',
            b'{"type":"duration"}\n',
            b'[1,2,3]\n',
            b'{"type":"nope"}\n',
        ]
        for raw in cases:
            dec = JsonLinesDecoder(lambda *a: None, lambda *a: None)
            with self.assertRaises(TimingError):
                dec.feed(raw)
                dec.finish()

    def test_truncated_utf8_tail_raises(self):
        dec = JsonLinesDecoder(lambda *a: None, lambda *a: None)
        dec.feed(b'{"type":"word","value":"\xe7\x94')  # cut mid-character
        with self.assertRaises(TimingError) as cm:
            dec.finish()
        self.assertIn(cm.exception.code, ("TIMING_TRUNCATED", "TIMING_BAD_UTF8"))

    def test_empty_stream_raises(self):
        dec = JsonLinesDecoder(lambda *a: None, lambda *a: None)
        with self.assertRaises(TimingError):
            dec.finish()


# ---------------------------------------------------------------------------
# session-level timing behaviour
# ---------------------------------------------------------------------------

def line1_records():
    text = "甲乙开门。"
    # 甲乙 = bytes 0..6, 开 = 6..9, 门。 = 9..15
    return word_records_for(text, [(0, 6, 0), (6, 9, 200), (9, 15, 400)]) + \
        [{"type": "duration", "duration": 1000}]


def line2_records():
    # "第二句。" length: 第=3 二=3 句=3 。=3 -> 12 bytes
    return [{"type": "duration", "duration": 800}]


def two_line_payload():
    return jsonl(line1_records() + line2_records())


class SessionTimingTests(unittest.TestCase):
    def setUp(self):
        self.sess = make_session()
        feed_xml(self.sess, PLAY)

    def tearDown(self):
        self.sess.close()

    def test_claim_text_is_decoded_dialogue_without_marks(self):
        self.sess.assign("甲", "v1")
        line = self.sess.claim()["line"]
        self.assertEqual(line["text"], "甲乙开门。")
        self.assertNotIn("mark", line["text"])
        self.assertNotIn("关门", line["text"])

    def test_first_recording_publishes_per_line(self):
        data = jsonl(line1_records())
        upload = self.sess.begin_timing("s1", 1, "json")
        upload.new_decoder().feed(data)
        # Do NOT finish yet: line 1's duration has arrived and is queryable.
        t1 = self.sess.timing_for_seq(1)
        self.assertTrue(t1["aligned"])
        self.assertEqual(t1["duration_ms"], 1000)
        self.assertEqual(t1["marks"], [{"name": "关门", "offset": 3,
                                        "time": 400}])
        # Whole-play time is available because this line and all before it
        # are finished (there is nothing before seq 1).
        self.assertEqual((t1["play_start"], t1["play_end"]), (0, 1000))
        # A stream covering a clean prefix may finish (the synthesis side may
        # report claimed blocks in parts); line 1 stays published.
        result = self.sess.finish_timing(upload)
        self.assertEqual(result["lines"], 1)
        self.assertTrue(self.sess.timing_for_seq(1)["aligned"])

    def test_full_stream_gives_whole_play_time(self):
        self.sess.record_timing("s1", 1, "json", [two_line_payload()])
        t1 = self.sess.timing_for_seq(1)
        t2 = self.sess.timing_for_seq(2)
        self.assertEqual((t1["play_start"], t1["play_end"]), (0, 1000))
        self.assertEqual((t2["play_start"], t2["play_end"]), (1000, 1800))
        # Line 2 carries two marks but no words; both fall back to duration.
        self.assertEqual([m["time"] for m in t2["marks"]], [800, 800])

    def test_play_time_only_after_preceding_lines(self):
        # Line 2 is recorded first (a stream may start at any seq): it is
        # aligned, but its whole-play time needs line 1, which is untimed.
        self.sess.record_timing("s", 2, "json", [jsonl(line2_records())])
        body = self.sess.timing_for_seq(2)
        self.assertTrue(body["aligned"])
        self.assertEqual(body["duration_ms"], 800)
        self.assertIsNone(body["play_start"])
        self.assertIsNone(body["play_end"])
        # Once line 1 lands, line 2's whole-play time becomes knowable.
        self.sess.record_timing("s1", 1, "json", [jsonl(line1_records())])
        body = self.sess.timing_for_seq(2)
        self.assertEqual((body["play_start"], body["play_end"]), (1000, 1800))

    def test_subset_rerecord_shifts_later_lines(self):
        self.sess.record_timing("s1", 1, "json", [two_line_payload()])
        # Re-record only line 1 (seq 1), to a shorter duration.
        new_line1 = word_records_for("甲乙开门。",
                                     [(0, 6, 0), (6, 9, 50), (9, 15, 60)]) + \
            [{"type": "duration", "duration": 300}]
        self.sess.record_timing("s2", 1, "json", [jsonl(new_line1)])
        # Line 2 keeps its own 800ms but now starts after line 1's 300ms.
        t2 = self.sess.timing_for_seq(2)
        self.assertEqual(t2["duration_ms"], 800)
        self.assertEqual((t2["play_start"], t2["play_end"]), (300, 1100))
        self.assertEqual(self.sess.timing_for_seq(1)["duration_ms"], 300)

    def test_abort_discards_open_stream(self):
        self.sess.record_timing("s1", 1, "json", [two_line_payload()])
        payload = jsonl(line1_records())  # would re-record line 1
        upload = self.sess.begin_timing("s2", 1, "json")
        upload.new_decoder().feed(payload)
        self.sess.abort_timing(upload)
        self.assertEqual(self.sess.timing_for_seq(1)["duration_ms"], 1000)
        # The same stream id can be reused after abort.
        self.sess.record_timing("s2", 1, "json", [two_line_payload()])

    def test_recording_split_equivalence(self):
        payload = two_line_payload()
        expected = None
        for trial, (name, chunks) in enumerate(split_schemes(payload, seed=7)):
            sess = make_session()
            try:
                feed_xml(sess, PLAY)
                sess.record_timing("s", 1, "json", chunks)
                got = (sess.timing_for_seq(1), sess.timing_for_seq(2))
                if expected is None:
                    expected = got
                self.assertEqual(got, expected, name)
            finally:
                sess.close()

    def test_rerecord_keeps_old_until_finish_then_replaces_and_shifts(self):
        self.sess.record_timing("s1", 1, "json", [two_line_payload()])

        # New recording changes line 1 duration to 500 (shorter).  While it is
        # in flight, queries must still see the old 1000/1800 layout.
        new_line1 = word_records_for("甲乙开门。",
                                     [(0, 6, 0), (6, 9, 100), (9, 15, 200)]) + \
            [{"type": "duration", "duration": 500}]
        new_line2 = [{"type": "duration", "duration": 800}]
        payload = jsonl(new_line1 + new_line2)
        upload = self.sess.begin_timing("s2", 1, "json")
        upload.new_decoder().feed(payload)
        # Line 1 re-record is pending -> old value still visible.
        old = self.sess.timing_for_seq(1)
        self.assertEqual(old["duration_ms"], 1000)
        self.assertEqual(old["marks"][0]["time"], 400)
        self.assertEqual(self.sess.timing_for_seq(2)["play_start"], 1000)

        # Before the stream finishes, another attempt is refused.
        with self.assertRaises(TimingError):
            self.sess.begin_timing("s3", 1, "json")

        self.sess.finish_timing(upload)
        after = self.sess.timing_for_seq(1)
        self.assertEqual(after["duration_ms"], 500)
        self.assertEqual(after["marks"][0]["time"], 200)
        # Line 2's start shifts with the shorter line 1.
        self.assertEqual(self.sess.timing_for_seq(2)["play_start"], 500)

    def test_failed_rerecord_rolls_back_only_this_result(self):
        self.sess.record_timing("s1", 1, "json", [two_line_payload()])
        baseline = (self.sess.timing_for_seq(1), self.sess.timing_for_seq(2))

        new_line1 = word_records_for("甲乙开门。",
                                     [(0, 6, 0), (6, 9, 1), (9, 15, 2)]) + \
            [{"type": "duration", "duration": 5}]
        payload = jsonl(new_line1 + line2_records())
        upload = self.sess.begin_timing("s2", 1, "json")
        upload.new_decoder().feed(payload[:len(payload) // 2])  # cut mid
        with self.assertRaises(TimingError):
            self.sess.finish_timing(upload)
        # Old timings survive intact.
        self.assertEqual((self.sess.timing_for_seq(1),
                          self.sess.timing_for_seq(2)), baseline)

    def test_bad_value_bytes_rejected(self):
        bad = [{"type": "word", "time": 1, "start": 0, "end": 3,
                "value": "乙"},  # bytes 0..3 are 甲
               {"type": "duration", "duration": 10}]
        with self.assertRaises(TimingError) as cm:
            self.sess.record_timing("s", 1, "json", [jsonl(bad)])
        self.assertEqual(cm.exception.code, "TIMING_RANGE_MISMATCH")
        self.assertFalse(self.sess.timing_for_seq(1)["aligned"])

    def test_range_out_of_bounds_and_misaligned_rejected(self):
        for rec, code in [
            ({"type": "word", "time": 1, "start": 0, "end": 999,
              "value": "x"}, "TIMING_BAD_RANGE"),
            ({"type": "word", "time": 1, "start": 1, "end": 4,
              "value": "x"}, "TIMING_BAD_RANGE"),
        ]:
            with self.assertRaises(TimingError) as cm:
                self.sess.record_timing(
                    "s", 1, "json", [jsonl([rec,
                                            {"type": "duration",
                                             "duration": 5}])])
            self.assertEqual(cm.exception.code, code)

    def test_truncated_stream_errors_and_first_lines_persist(self):
        self.sess.record_timing("s0", 1, "json", [two_line_payload()])
        baseline = (self.sess.timing_for_seq(1), self.sess.timing_for_seq(2))
        # Second stream re-records both lines, then is cut inside line 2's
        # duration record.  Nothing from it may survive.
        payload = jsonl(line1_records() + line2_records())
        cut = payload.rindex(b'{"type": "duration", "duration": 800}')
        with self.assertRaises(TimingError) as cm:
            self.sess.record_timing("s", 1, "json", [payload[:cut + 10]])
        self.assertEqual(cm.exception.code, "TIMING_BAD_JSON")
        self.assertEqual((self.sess.timing_for_seq(1),
                          self.sess.timing_for_seq(2)), baseline)

    def test_unknown_seq_and_extra_records(self):
        # Start past the script.
        with self.assertRaises(TimingError) as cm:
            self.sess.record_timing("s", 3, "json", [two_line_payload()])
        self.assertEqual(cm.exception.code, "TIMING_BAD_SEQ")
        # More durations than lines.
        payload = jsonl(line1_records() + line2_records() +
                        [{"type": "duration", "duration": 1}])
        with self.assertRaises(TimingError) as cm:
            self.sess.record_timing("s", 1, "json", [payload])
        self.assertEqual(cm.exception.code, "TIMING_UNKNOWN_SEQ")

    def test_no_lines_yet(self):
        sess = make_session()
        try:
            with self.assertRaises(TimingError) as cm:
                sess.record_timing("s", 1, "json", [b""])
            self.assertEqual(cm.exception.code, "TIMING_NO_LINES")
        finally:
            sess.close()

    def test_timing_for_unknown_line_is_404(self):
        with self.assertRaises(SessionError) as cm:
            self.sess.timing_for_seq(99)
        self.assertEqual(cm.exception.status, 404)


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def start_server():
    tmp = tempfile.mkdtemp(prefix="rp-timing-http-")
    manager = SessionManager(spool_dir=tmp, default_config={
        "voices": ["v1", "v2"], "roles": ["甲"]})
    server = RadioServer(("127.0.0.1", 0), RadioPlayHandler, manager)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address
    return server, thread, manager, f"http://{host}:{port}"


def http_json(base, method, path, payload=None, expect=200):
    data = None
    headers = {}
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(base + path, data=data, headers=headers,
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            body = r.read()
            status = r.status
    except urllib.error.HTTPError as exc:
        body = exc.read()
        status = exc.code
    assert status == expect, f"{method} {path}: {status} {body[:300]}"
    return json.loads(body.decode()) if body else {}


def http_raw(base, method, path, body=b"", headers=None):
    req = urllib.request.Request(base + path, data=body, method=method,
                                 headers=headers or
                                 {"Content-Type": "application/x-ndjson"})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


class HttpTimingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server, cls.thread, cls.manager, cls.base = start_server()

    def setUp(self):
        # Each test starts from a clean default session with the two-line play.
        http_json(self.base, "POST", "/api/reset", {})
        status, _ = http_raw(self.base, "POST", "/api/feed", PLAY.encode())
        assert status == 200
        http_json(self.base, "POST", "/api/finish", {})

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.manager.close_all()

    def test_claim_then_timing_roundtrip(self):
        http_json(self.base, "POST", "/api/assign", {"role": "甲", "voice": "v1"})
        line = http_json(self.base, "GET", "/api/claim")["line"]
        self.assertEqual(line["text"], "甲乙开门。")

        status, body = http_raw(
            self.base, "POST",
            "/api/timing?stream_id=job1&first_seq=1&final=1",
            two_line_payload())
        self.assertEqual(status, 200, body[:300])
        summary = json.loads(body)
        self.assertTrue(summary["committed"])
        self.assertTrue(summary["play_complete"])
        self.assertEqual(summary["play_duration_ms"], 1800)

        t = http_json(self.base, "GET", "/api/timing/lines/1")["timing"]
        self.assertEqual(t["marks"], [{"name": "关门", "offset": 3, "time": 400}])
        self.assertEqual((t["play_start"], t["play_end"]), (0, 1000))
        t2 = http_json(self.base, "GET", "/api/timing/lines/2")["timing"]
        self.assertEqual(t2["play_start"], 1000)

    def test_bytewise_http_upload_equals_whole(self):
        # Re-record both lines, one byte per request, final flag on the last.
        payload = jsonl(line1_records() + line2_records())
        for i, b in enumerate(payload):
            last = i == len(payload) - 1
            status, body = http_raw(
                self.base, "POST",
                "/api/timing?stream_id=bytes&first_seq=1"
                + ("&final=1" if last else ""),
                bytes([b]))
            self.assertEqual(status, 200 if last else 202, body[:200])
        t = http_json(self.base, "GET", "/api/timing/lines/1")["timing"]
        self.assertEqual(t["duration_ms"], 1000)
        t2 = http_json(self.base, "GET", "/api/timing/lines/2")["timing"]
        self.assertEqual(t2["play_start"], 1000)

    def test_resumable_http_stream_is_split_invariant(self):
        # Same payload split at arbitrary points across requests; result must
        # equal the one-shot upload used elsewhere in this class.
        payload = jsonl(line1_records() + line2_records())
        cuts = [0, 1, 7, 33, 61, 100, 155, len(payload)]
        for i in range(len(cuts) - 1):
            chunk = payload[cuts[i]:cuts[i + 1]]
            last = i == len(cuts) - 2
            status, _ = http_raw(
                self.base, "POST",
                "/api/timing?stream_id=split&first_seq=1"
                + ("&final=1" if last else ""),
                chunk)
            self.assertEqual(status, 200 if last else 202)
        one = http_json(self.base, "GET", "/api/timing/lines/1")["timing"]
        self.assertEqual(one["duration_ms"], 1000)
        self.assertEqual(one["marks"][0]["time"], 400)

    def test_stream_without_final_is_not_visible_as_a_new_version(self):
        # Establish a first recording.
        http_raw(self.base, "POST",
                 "/api/timing?stream_id=seed&first_seq=1&final=1",
                 two_line_payload())
        # A re-record without final=1 must keep the old values.
        payload = jsonl(
            word_records_for("甲乙开门。",
                             [(0, 6, 0), (6, 9, 9), (9, 15, 9)]) +
            [{"type": "duration", "duration": 5}] +
            [{"type": "duration", "duration": 5}])
        status, _ = http_raw(
            self.base, "POST", "/api/timing?stream_id=open&first_seq=1",
            payload)
        self.assertEqual(status, 202)
        t = http_json(self.base, "GET", "/api/timing/lines/1")["timing"]
        self.assertEqual(t["duration_ms"], 1000)

    def test_error_rolls_back_this_stream(self):
        # Seed a good recording so a failed re-record has something to keep.
        http_raw(self.base, "POST",
                 "/api/timing?stream_id=seed2&first_seq=1&final=1",
                 two_line_payload())
        before = http_json(self.base, "GET", "/api/timing/lines/1")["timing"]
        bad = jsonl([{"type": "word", "time": 1, "start": 0, "end": 3,
                      "value": "WRONG"},
                     {"type": "duration", "duration": 5}])
        status, body = http_raw(
            self.base, "POST",
            "/api/timing?stream_id=bad&first_seq=1&final=1", bad)
        self.assertEqual(status, 400)
        err = json.loads(body)["error"]
        self.assertEqual(err["code"], "TIMING_RANGE_MISMATCH")
        self.assertIn("rolled_back", err)
        self.assertFalse(err["rolled_back"])
        after = http_json(self.base, "GET", "/api/timing/lines/1")["timing"]
        self.assertEqual(after, before)

    def test_truncated_http_body(self):
        payload = jsonl(line1_records() + line2_records())
        status, body = http_raw(
            self.base, "POST",
            "/api/timing?stream_id=trunc&first_seq=1&final=1",
            payload[:len(payload) - 5])
        self.assertEqual(status, 400)
        self.assertIn(json.loads(body)["error"]["code"],
                      ("TIMING_BAD_JSON", "TIMING_TRUNCATED",
                       "TIMING_BAD_UTF8"))

    def test_session_scoped_timing(self):
        created = http_json(self.base, "POST", "/api/sessions",
                            {"voices": ["w1", "w2"], "roles": ["A"]},
                            expect=201)
        sid = created["session"]["session_id"]
        script = '<play><line role="A">ab<mark name="m"/>c</line></play>'
        http_raw(self.base, "POST", f"/api/sessions/{sid}/feed", script.encode())
        http_json(self.base, "POST", f"/api/sessions/{sid}/finish", {})
        recs = [{"type": "word", "time": 7, "start": 0, "end": 3, "value": "abc"},
                {"type": "duration", "duration": 20}]
        status, _ = http_raw(
            self.base, "POST",
            f"/api/sessions/{sid}/timing?first_seq=1&final=1",
            jsonl(recs))
        self.assertEqual(status, 200)
        t = http_json(self.base, "GET", f"/api/sessions/{sid}/timing/lines/1")["timing"]
        self.assertEqual(t["marks"], [{"name": "m", "offset": 2, "time": 7}])


if __name__ == "__main__":
    unittest.main(verbosity=2)
