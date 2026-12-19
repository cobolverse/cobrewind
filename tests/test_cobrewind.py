"""cobrewind's tests. They record real runs, so they need cobol2rust
(COBREWIND_COBOL2RUST, PATH or ../cobol2rust) and rustc; the byte-layout
test also needs GnuCOBOL's cobc (skipped without it).

  python -m unittest discover -s tests -v
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, ROOT)
import cobrewind as cr  # noqa: E402

LEDGER = os.path.join(ROOT, "examples", "ledger.cbl")


def line_of(path, text):
    with open(path) as f:
        for i, ln in enumerate(f, 1):
            if text in ln:
                return i
    raise AssertionError(f"{text!r} not in {path}")


class Recorded(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp(prefix="cobrewind-test-")
        cls.trace, cls.result = cr.record(LEDGER, outdir=cls.tmp)
        cls.t = cr.Trace(cls.trace)

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def sess(self):
        return cr.Session(self.t)


class TestRecord(Recorded):
    def test_run_output_is_the_programs(self):
        self.assertEqual(self.result["stdout"],
                         "account 1042 ACME    \ntotal: +0000539.99\n")
        self.assertEqual(self.t.output_until(self.t.n), self.result["stdout"])
        self.assertEqual(self.t.end["kind"], "end")

    def test_lines_and_paragraphs(self):
        s = self.sess()
        f, line, para, stmt = self.t.where(s.pos)
        self.assertEqual(os.path.basename(f), "ledger.cbl")
        self.assertEqual(line, line_of(LEDGER, "MOVE 1042 TO WS-ID"))
        self.assertEqual(para, "MAIN")


class TestWho(Recorded):
    def test_who_changed_the_total(self):
        s = self.sess()
        s.goto(self.t.n)
        it, steps = s.who("WS-TOTAL")
        self.assertEqual(len(steps), 6)          # five ADDs and the fee
        j, changes = steps[0]
        _f, line, para, _st = self.t.where(j)
        self.assertEqual(para, "LARGE-ACCOUNT-FEE")
        self.assertEqual(line, line_of(LEDGER, "SUBTRACT 25 FROM WS-TOTAL"))
        self.assertEqual(changes, [("WS-TOTAL", "564.99", "539.99")])

    def test_who_is_relative_to_the_position(self):
        s = self.sess()
        first_add = self.t.w_steps[self.t.find("WS-TOTAL")[0].slot][0]
        s.goto(first_add)               # before the first ADD runs
        self.assertEqual(s.who("WS-TOTAL")[1], [])
        s.goto(first_add + 1)
        self.assertEqual(s.who("WS-TOTAL")[1][0][1],
                         [("WS-TOTAL", "0.00", "120.50")])

    def test_table_element_and_group(self):
        s = self.sess()
        s.goto(self.t.n)
        self.assertEqual(s.who("WS-AMT(4)")[1][0][1],
                         [("WS-AMT(4)", "0.00", "-40.75")])
        # a group's history is its elementary items'
        names = {c[0] for _j, ch in s.who("WS-ACCOUNT")[1] for c in ch}
        self.assertEqual(names, {"WS-ID", "WS-NAME", "WS-BAL"})


class TestBytes(Recorded):
    def test_packed_and_zoned(self):
        s = self.sess()
        s.goto(self.t.n)
        it, _ = self.t.find("WS-ACCOUNT")
        base, data, spans = self.t.item_bytes(it, s.pos)
        self.assertEqual(data, b"1042ACME    " + bytes.fromhex("0053999c"))
        self.assertEqual([x[2] for x in spans], ["WS-ID", "WS-NAME", "WS-BAL"])
        it, _ = self.t.find("WS-AMT")
        _b, data, _s = self.t.item_bytes(it, s.pos, 4)
        self.assertEqual(data, b"000407u")     # -40.75: overpunched sign

    def test_bytes_follow_the_position(self):
        s = self.sess()
        it, _ = self.t.find("WS-BAL")
        self.assertEqual(self.t.item_bytes(it, 0)[1], bytes.fromhex("0000000c"))


@unittest.skipUnless(shutil.which("cobc"), "GnuCOBOL (cobc) not installed")
class TestBytesMatchGnuCOBOL(unittest.TestCase):
    """The byte map is GnuCOBOL's storage: DISPLAY of a group shows it."""

    SRC = """       IDENTIFICATION DIVISION.
       PROGRAM-ID. LAYOUT.
       DATA DIVISION.
       WORKING-STORAGE SECTION.
       01 WS-REC.
          05 WS-ID      PIC 9(4).
          05 WS-NAME    PIC X(6).
          05 WS-AMT     PIC S9(3)V99.
          05 WS-PK      PIC S9(5)V99 COMP-3.
          05 WS-UPK     PIC 9(4) COMP-3.
          05 WS-T       PIC S99 OCCURS 3.
       PROCEDURE DIVISION.
       MAIN.
           MOVE 77 TO WS-ID
           MOVE "ab" TO WS-NAME
           MOVE -12.34 TO WS-AMT
           MOVE -1234.5 TO WS-PK
           MOVE 321 TO WS-UPK
           MOVE 5 TO WS-T(1)
           MOVE -6 TO WS-T(2)
           MOVE 0 TO WS-T(3)
           DISPLAY WS-REC
           STOP RUN.
"""

    def test_layout(self):
        tmp = tempfile.mkdtemp(prefix="cobrewind-layout-")
        try:
            src = os.path.join(tmp, "layout.cbl")
            with open(src, "w") as f:
                f.write(self.SRC)
            exe = os.path.join(tmp, "layout-cobc")
            subprocess.run(["cobc", "-x", "-o", exe, src], check=True)
            with subprocess.Popen([exe], stdout=subprocess.PIPE) as p:
                want = p.stdout.read().rstrip(b"\n")
            # cobol2rust does not DISPLAY a group that holds a table, and
            # need not: cobrewind builds the image from the fields
            src2 = os.path.join(tmp, "layout2.cbl")
            with open(src2, "w") as f:
                f.write(self.SRC.replace("DISPLAY WS-REC", "CONTINUE"))
            trace, _ = cr.record(src2, outdir=os.path.join(tmp, "rw"))
            t = cr.Trace(trace)
            it, _ = t.find("WS-REC")
            self.assertEqual(t.item_bytes(it, t.n)[1], want)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class TestMotion(Recorded):
    def test_step_back_undoes_step(self):
        s = self.sess()
        seen = [s.pos]
        while s.pos < self.t.n:
            s.step()
            seen.append(s.pos)
        back = [s.pos]
        while s.pos > seen[0]:
            s.step(back=True)
            back.append(s.pos)
        self.assertEqual(back, seen[::-1])

    def test_next_steps_over_perform(self):
        s = self.sess()
        perform = line_of(LEDGER, "PERFORM ADD-ALL")
        while self.t.where(s.pos)[1] != perform:
            s.step()
        s.next()
        self.assertEqual(self.t.where(s.pos)[1],
                         line_of(LEDGER, "PERFORM APPLY-FEES"))
        s.next(back=True)
        self.assertEqual(self.t.where(s.pos)[1], perform)

    def test_finish_and_frames(self):
        s = self.sess()
        s.set_breakpoints(LEDGER, [line_of(LEDGER, "SUBTRACT 25")])
        self.assertEqual(s.cont()[0], "breakpoint")
        names = [n for _q, n in self.t.frames(s.pos)]
        self.assertEqual(names, ["LARGE-ACCOUNT-FEE", "APPLY-FEES", "MAIN"])
        s.finish(back=True)            # back to the PERFORM that called it
        self.assertEqual(self.t.where(s.pos)[1],
                         line_of(LEDGER, "PERFORM LARGE-ACCOUNT-FEE"))

    def test_breakpoint_moves_to_code(self):
        s = self.sess()
        blank = line_of(LEDGER, "PROCEDURE DIVISION")
        (want, got), = s.set_breakpoints(LEDGER, [blank])
        self.assertEqual(got, line_of(LEDGER, "MOVE 1042 TO WS-ID"))

    def test_watch_forward_and_back(self):
        s = self.sess()
        s.set_watch(["WS-TOTAL"])
        reason, hits = s.cont()
        self.assertEqual(reason, "data breakpoint")
        (_n, slot, j), = hits
        self.assertEqual(self.t.value(slot, s.pos), "120.50")
        s.goto(self.t.n)
        reason, hits = s.cont(back=True)
        (_n, slot, j), = hits
        self.assertEqual(s.pos, j)     # on the statement that changed it
        self.assertEqual(self.t.where(s.pos)[2], "LARGE-ACCOUNT-FEE")
        self.assertEqual(self.t.value(slot, s.pos), "564.99")
        s.set_watch([])
        self.assertEqual(s.cont(back=True)[0], "entry")


class TestPanic(Recorded):
    def test_crash_position(self):
        """A trace that ends in a panic stops on the statement that died."""
        tmp = tempfile.mkdtemp(prefix="cobrewind-panic-")
        try:
            dst = os.path.join(tmp, "p.trace")
            with open(self.trace) as f:
                recs = [json.loads(x) for x in f]
            steps = [r for r in recs if r["t"] == "s"]
            keep = recs[:2] + steps[:5]
            keep.append({"t": "panic", "pc": steps[5]["pc"]})
            with open(dst, "w") as f:
                f.write("\n".join(json.dumps(r) for r in keep) + "\n")
            shutil.copy(os.path.splitext(self.trace)[0] + ".rewind.json",
                        os.path.join(tmp, "p.rewind.json"))
            with open(os.path.join(tmp, "p.stderr"), "w") as f:
                f.write("thread 'main' panicked at p.rs:1:1:\nboom\n")
            t = cr.Trace(dst)
            s = cr.Session(t)
            self.assertEqual(s.cont()[0], "end")
            self.assertEqual(t.where(s.pos), self.t.where(5))
            self.assertIn("crashed", s.end_text())
            self.assertIn("boom", s.end_text())
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


class DapClient:
    def __init__(self):
        self.p = subprocess.Popen([sys.executable, os.path.join(ROOT,
                                                                "cobrewind.py"),
                                   "dap"], stdin=subprocess.PIPE,
                                  stdout=subprocess.PIPE)
        self.seq = 0
        self.msgs = []
        self.cv = threading.Condition()
        threading.Thread(target=self._reader, daemon=True).start()

    def _reader(self):
        f = self.p.stdout
        while True:
            hdr = f.readline()
            if not hdr:
                return
            n = int(hdr.split(b":")[1])
            f.readline()
            m = json.loads(f.read(n))
            with self.cv:
                self.msgs.append(m)
                self.cv.notify_all()

    def request(self, cmd, **args):
        self.seq += 1
        body = json.dumps({"seq": self.seq, "type": "request",
                           "command": cmd, "arguments": args}).encode()
        self.p.stdin.write(b"Content-Length: %d\r\n\r\n" % len(body) + body)
        self.p.stdin.flush()
        seq = self.seq
        return self.wait(lambda m: m.get("type") == "response"
                         and m.get("request_seq") == seq)

    def wait(self, pred, timeout=120):
        with self.cv:
            ok = self.cv.wait_for(lambda: any(pred(m) for m in self.msgs),
                                  timeout)
            assert ok, f"timed out; got {self.msgs[-5:]}"
            for i, m in enumerate(self.msgs):
                if pred(m):
                    return self.msgs.pop(i)

    def stopped(self):
        return self.wait(lambda m: m.get("event") == "stopped")["body"]

    def close(self):
        self.request("disconnect")
        self.p.stdin.close()
        self.p.wait(10)
        self.p.stdout.close()


class TestDap(unittest.TestCase):
    def test_session(self):
        tmp = tempfile.mkdtemp(prefix="cobrewind-dap-")
        c = DapClient()
        try:
            caps = c.request("initialize", adapterID="cobrewind")["body"]
            self.assertTrue(caps["supportsStepBack"])
            self.assertTrue(caps["supportsDataBreakpoints"])
            r = c.request("launch", program=LEDGER, outDir=tmp)
            self.assertTrue(r["success"], r.get("message"))
            c.wait(lambda m: m.get("event") == "initialized")
            fee = line_of(LEDGER, "SUBTRACT 25")
            bp = c.request("setBreakpoints", source={"path": LEDGER},
                           breakpoints=[{"line": fee}])
            self.assertTrue(bp["body"]["breakpoints"][0]["verified"])
            c.request("configurationDone")
            self.assertEqual(c.stopped()["reason"], "entry")

            c.request("continue", threadId=1)
            self.assertEqual(c.stopped()["reason"], "breakpoint")
            st = c.request("stackTrace", threadId=1)["body"]["stackFrames"]
            self.assertEqual([f["name"] for f in st],
                             ["LARGE-ACCOUNT-FEE", "APPLY-FEES", "MAIN"])
            self.assertEqual(st[0]["line"], fee)

            # data breakpoint on WS-TOTAL, then run backward to its writer
            info = c.request("dataBreakpointInfo", name="WS-TOTAL")["body"]
            self.assertEqual(info["accessTypes"], ["write"])
            c.request("setBreakpoints", source={"path": LEDGER},
                      breakpoints=[])
            c.request("setDataBreakpoints",
                      breakpoints=[{"dataId": info["dataId"]}])
            c.request("reverseContinue", threadId=1)
            ev = c.stopped()
            self.assertEqual(ev["reason"], "data breakpoint")
            self.assertIn('"465.00" -> "564.99"', ev["text"])
            st = c.request("stackTrace", threadId=1)["body"]["stackFrames"]
            self.assertEqual(st[0]["line"],
                             line_of(LEDGER, "ADD WS-AMT(WS-I)"))

            # variables: the total before the ADD, the record's bytes
            sc = c.request("scopes", frameId=1)["body"]["scopes"]
            data = next(s for s in sc if s["name"] == "Data")
            vs = c.request("variables", variablesReference=data[
                "variablesReference"])["body"]["variables"]
            by = {v["name"]: v for v in vs}
            self.assertEqual(by["WS-TOTAL"]["value"], '"465.00"')
            acct = c.request("variables", variablesReference=by["WS-ACCOUNT"][
                "variablesReference"])["body"]["variables"]
            self.assertEqual([v["name"] for v in acct],
                             ["WS-ID", "WS-NAME", "WS-BAL", "<bytes>"])

            c.request("stepBack", threadId=1)
            c.stopped()
            ev = c.request("evaluate", expression="who WS-TOTAL",
                           context="repl")["body"]["result"]
            self.assertIn('"195.75" -> "505.75"', ev)
            hov = c.request("evaluate", expression="WS-NAME",
                            context="hover")["body"]["result"]
            self.assertTrue(hov.startswith('"ACME    "'))

            c.request("setDataBreakpoints", breakpoints=[])
            c.request("continue", threadId=1)
            ev = c.stopped()
            self.assertIn("ended", ev.get("text", ""))
        finally:
            c.close()
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
