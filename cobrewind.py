#!/usr/bin/env python3
"""cobrewind: a time-travel debugger for COBOL.

cobol2rust --trace builds a COBOL program that logs every statement it runs
and every field each statement changes. cobrewind records such a run once,
then lets you move through it in both directions: step back, run backward
to a breakpoint, or ask "who last changed WS-TOTAL, and from what?". It
speaks the Debug Adapter Protocol, so VS Code (with cobls) can drive it.

  cobrewind record prog.cbl            # compile with --trace, run, keep the trace
  cobrewind who prog.trace WS-TOTAL    # every change to WS-TOTAL, newest first
  cobrewind bytes prog.trace WS-REC --at 120
  cobrewind repl prog.trace            # step / back / continue / reverse ...
  cobrewind run prog.cbl               # record, then the repl
  cobrewind dap                        # Debug Adapter Protocol on stdin/stdout

Python 3.9+, standard library only.
"""
import argparse
import bisect
import decimal
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import threading
from array import array

__version__ = "0.1.0"


class RewindError(Exception):
    pass


# ---------------------------------------------------------------------------
# Recording: cobol2rust --trace, rustc, run with COBREWIND_TRACE
# ---------------------------------------------------------------------------

def find_cobol2rust(explicit=None):
    """The cobol2rust command, as an argv list."""
    cands = [explicit, os.environ.get("COBREWIND_COBOL2RUST")]
    for c in cands:
        if c:
            return _script_argv(c)
    for name in ("cobol2rust.py", "cobol2rust"):
        p = shutil.which(name)
        if p:
            return _script_argv(p)
    here = os.path.dirname(os.path.abspath(__file__))
    for p in (os.path.join(here, "..", "cobol2rust", "cobol2rust.py"),
              os.path.join(here, "cobol2rust", "cobol2rust.py")):
        if os.path.isfile(p):
            return _script_argv(p)
    raise RewindError(
        "cobol2rust not found: pass --cobol2rust PATH, set "
        "COBREWIND_COBOL2RUST, or put cobol2rust.py on PATH "
        "(https://github.com/cobolverse/cobol2rust)")


def _script_argv(path):
    if path.endswith(".py"):
        return [sys.executable, path]
    return shlex.split(path) if " " in path and not os.path.exists(path) \
        else [path]


def record(source, outdir=None, cobol2rust=None, rustc=None, parser=None,
           stdin=None, cwd=None, args=(), max_steps=None, env=None,
           log=None):
    """Compile `source` with --trace, run it once and keep its trace.
    Returns (trace path, run result dict)."""
    log = log or (lambda s: None)
    source = os.path.abspath(source)
    if not os.path.isfile(source):
        raise RewindError(f"no such file: {source}")
    stem = os.path.splitext(os.path.basename(source))[0]
    outdir = os.path.abspath(outdir or os.path.join(
        os.path.dirname(source), ".cobrewind"))
    os.makedirs(outdir, exist_ok=True)
    rs = os.path.join(outdir, stem + ".rs")
    exe = os.path.join(outdir, stem + (".exe" if os.name == "nt" else ""))
    trace = os.path.join(outdir, stem + ".trace")
    cmd = find_cobol2rust(cobol2rust) + ["--trace", "--backend", "classic",
                                         source, "-o", rs]
    if parser:
        cmd += ["--parser", parser]
    log(f"cobol2rust --trace {os.path.basename(source)}")
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        raise RewindError("cobol2rust failed:\n" + (r.stderr or r.stdout).strip())
    rc_cmd = shlex.split(rustc or os.environ.get("COBOL2RUST_RUSTC", "rustc"))
    log("rustc")
    r = subprocess.run(rc_cmd + ["-O", rs, "-o", exe], capture_output=True,
                       text=True)
    if r.returncode:
        raise RewindError("rustc failed:\n" + r.stderr.strip())
    run_env = dict(os.environ)
    run_env.update(env or {})
    run_env["COBREWIND_TRACE"] = trace
    if max_steps:
        run_env["COBREWIND_MAX_STEPS"] = str(max_steps)
    log("recording the run")
    fin = open(stdin, "rb") if stdin else subprocess.DEVNULL
    try:
        r = subprocess.run([exe] + list(args), cwd=cwd or os.path.dirname(source),
                           stdin=fin, capture_output=True, env=run_env)
    finally:
        if stdin:
            fin.close()
    stderr = r.stderr.decode("utf-8", "replace")
    with open(os.path.join(outdir, stem + ".stderr"), "w",
              encoding="utf-8") as f:
        f.write(stderr)
    if not os.path.exists(trace):
        raise RewindError("the program wrote no trace" +
                          (":\n" + stderr.strip() if stderr.strip() else ""))
    return trace, {"returncode": r.returncode,
                   "stdout": r.stdout.decode("utf-8", "replace"),
                   "stderr": stderr}


# ---------------------------------------------------------------------------
# The recorded run
# ---------------------------------------------------------------------------

class Item:
    """One data item from the symbol map."""

    def __init__(self, d, idx):
        self.__dict__.update(d)
        self.idx = idx
        self.children = []
        self.parent = None
        self.occurs = d.get("occurs") or 0

    @property
    def is_group(self):
        return self.type == "group"

    @property
    def root(self):
        it = self
        while it.parent is not None:
            it = it.parent
        return it

    def leaves(self):
        if not self.is_group:
            return [self]
        out = []
        for c in self.children:
            out.extend(c.leaves())
        return out

    def describe(self):
        if self.is_group:
            s = "group"
        else:
            s = f"PIC {self.pic}" if self.pic else self.type
        if self.usage and self.usage not in ("display",):
            s += " " + {"comp3": "COMP-3"}.get(self.usage, self.usage.upper())
        if self.occurs:
            s += f" OCCURS {self.occurs}"
        return s


class Trace:
    """A recorded run: positions 0..n. Position p is "about to run step p";
    the state there is the initial values plus the writes of steps 0..p-1.
    Position n is the end of the run."""

    def __init__(self, path, symbols=None):
        self.path = os.path.abspath(path)
        sym_path = symbols or (os.path.splitext(self.path)[0] + ".rewind.json")
        if not os.path.exists(sym_path):
            raise RewindError(f"no symbol map beside the trace: {sym_path} "
                              "(cobol2rust --trace writes it)")
        with open(sym_path, encoding="utf-8") as f:
            self.sym = json.load(f)
        if self.sym.get("format") != "cobrewind-symbols":
            raise RewindError(f"{sym_path} is not a cobrewind symbol map")
        self.files = [os.path.normcase(os.path.abspath(p))
                      for p in self.sym.get("files") or []]
        self.raw_files = list(self.sym.get("files") or [])
        self.slots = self.sym["slots"]
        self.blocks = {int(k): v for k, v in self.sym["blocks"].items()}
        self._load_items()
        self._load_trace()

    # -- symbols -------------------------------------------------------------
    def _load_items(self):
        self.items = [Item(d, i) for i, d in enumerate(self.sym["items"])]
        by = {}
        for it in self.items:
            by[it.name] = it
        self.by_name = by
        self.by_short = {}
        for it in self.items:
            if it.parents:
                it.parent = by.get(it.parents[-1])
                if it.parent:
                    it.parent.children.append(it)
            self.by_short.setdefault(it.short.upper(), []).append(it)
        self.roots = [it for it in self.items if it.parent is None]
        self.slot_item = {}
        for it in self.items:
            if not it.is_group:
                for k in range(max(1, it.occurs)):
                    self.slot_item[it.slot + k] = (it, k if it.occurs else None)
        self.area_slot = {}
        for i, name in enumerate(self.slots):
            m = re.match(r"<area (\d+)>$", name)
            if m:
                self.area_slot[int(m.group(1))] = i

    def find(self, name):
        """An item by name (qualified "A OF B" or short), and a subscript."""
        name = name.strip()
        m = re.match(r"^(.*?)\s*\(\s*(\d+)\s*\)$", name)
        sub = None
        if m:
            name, sub = m.group(1), int(m.group(2))
        key = re.sub(r"\s+", " ", name.upper())
        if key in self.by_name:
            return self.by_name[key], sub
        parts = re.split(r"\s+(?:OF|IN)\s+", key)
        cands = self.by_short.get(parts[0], [])
        if len(parts) > 1:
            cands = [c for c in cands
                     if all(q in [p.split(" OF ")[0] for p in c.parents] or
                            any(p.startswith(q) for p in c.parents)
                            for q in parts[1:])]
        if len(cands) == 1:
            return cands[0], sub
        if not cands:
            raise RewindError(f"no data item named {name}")
        raise RewindError(f"{name} is ambiguous: " +
                          ", ".join(c.name for c in cands))

    def slots_of(self, it, sub=None):
        if it.is_group:
            out = []
            for lf in it.leaves():
                out.extend(self._leaf_slots(lf, sub if self._under_table(
                    lf, it) else None))
            return out
        return self._leaf_slots(it, sub)

    def _under_table(self, lf, g):
        return bool(g.occurs) and lf.occurs == g.occurs

    def _leaf_slots(self, lf, sub):
        if lf.occurs:
            if sub is not None:
                if not 1 <= sub <= lf.occurs:
                    raise RewindError(f"{lf.short}({sub}) is out of range "
                                      f"(OCCURS {lf.occurs})")
                return [lf.slot + sub - 1]
            return list(range(lf.slot, lf.slot + lf.occurs))
        return [lf.slot]

    # -- the run ---------------------------------------------------------
    def _load_trace(self):
        ns = len(self.slots)
        self.init = [""] * ns
        self.pcs = array("q")
        self.depth = array("q")
        self.out = {}                      # step -> DISPLAY text
        self.step_w = []                   # step -> [(slot, value)]
        self.w_steps = [array("q") for _ in range(ns)]
        self.w_vals = [[] for _ in range(ns)]
        self.end = None                    # {"kind": end|panic|trunc, ...}
        self.prog = None
        with open(self.path, encoding="utf-8") as f:
            for ln in f:
                if not ln.strip():
                    continue
                r = json.loads(ln)
                t = r["t"]
                if t == "s":
                    j = len(self.pcs)
                    self.pcs.append(r["pc"])
                    self.depth.append(r["d"])
                    w = [tuple(x) for x in r["w"]]
                    self.step_w.append(w)
                    for s, v in w:
                        self.w_steps[s].append(j)
                        self.w_vals[s].append(v)
                    if r.get("o"):
                        self.out[j] = r["o"]
                elif t == "init":
                    for s, v in r["w"]:
                        self.init[s] = v
                elif t == "hdr":
                    self.prog = r.get("prog")
                elif t in ("end", "panic", "trunc"):
                    self.end = dict(r, kind=t)
                    if t == "panic" and r.get("o"):
                        self.out[len(self.pcs)] = r["o"]
        if self.end is None:
            self.end = {"kind": "cut", "t": "cut"}
        self.n = len(self.pcs)
        self.end_pc = self.end.get("pc") if self.end["kind"] == "panic" \
            else None
        stderr = os.path.splitext(self.path)[0] + ".stderr"
        self.stderr = ""
        if os.path.exists(stderr):
            with open(stderr, encoding="utf-8", errors="replace") as f:
                self.stderr = f.read()
        # stops: statements with a source line (paragraph-end blocks have none)
        self.stop = bytearray(self.n + 1)
        for p in range(self.n):
            b = self.blocks.get(self.pcs[p])
            if b and b.get("line") is not None:
                self.stop[p] = 1
        self.stop[self.n] = 1
        # positions per block id, for breakpoints
        self.pos_of_pc = {}
        for p, pc in enumerate(self.pcs):
            self.pos_of_pc.setdefault(pc, array("q")).append(p)
        # call frames: parent[p] = position of the PERFORM that opened the
        # paragraph running at p (-1 at the top level)
        self.parent = array("q", [-1]) * (self.n + 1)
        stack = []
        for p in range(self.n + 1):
            d = self.depth[p] if p < self.n else (self.depth[p - 1] if p else 0)
            while len(stack) > d:
                stack.pop()
            while len(stack) < d:
                stack.append(max(p - 1, 0))
            self.parent[p] = stack[-1] if stack else -1

    # -- queries ---------------------------------------------------------
    def depth_at(self, p):
        if p < self.n:
            return self.depth[p]
        return self.depth[p - 1] if p else 0

    def pc_at(self, p):
        if p < self.n:
            return self.pcs[p]
        if self.end_pc is not None:
            return self.end_pc
        return self.pcs[p - 1] if p else None

    def where(self, p):
        """(file path, line, paragraph, statement) of position p."""
        pc = self.pc_at(p)
        b = self.blocks.get(pc) if pc is not None else None
        if not b:
            return None, None, None, None
        f = b.get("file")
        path = self.raw_files[f] if f is not None and f < len(self.raw_files) \
            else None
        return path, b.get("line"), b.get("para"), b.get("comment")

    def value(self, slot, p):
        st = self.w_steps[slot]
        k = bisect.bisect_left(st, p)
        return self.w_vals[slot][k - 1] if k else self.init[slot]

    def last_write(self, slot, p):
        """Step that last wrote `slot` before position p, or None."""
        st = self.w_steps[slot]
        k = bisect.bisect_left(st, p)
        return st[k - 1] if k else None

    def next_write(self, slot, p):
        """First step at or after position p that writes `slot`."""
        st = self.w_steps[slot]
        k = bisect.bisect_left(st, p)
        return st[k] if k < len(st) else None

    def writes(self, slots, before=None):
        """Every write to any of `slots` (before position `before`), as
        (step, slot, old, new), newest first."""
        out = []
        for s in slots:
            st, vals = self.w_steps[s], self.w_vals[s]
            hi = len(st) if before is None else bisect.bisect_left(st, before)
            for k in range(hi):
                old = vals[k - 1] if k else self.init[s]
                out.append((st[k], s, old, vals[k]))
        out.sort(key=lambda w: (-w[0], w[1]))
        return out

    def frames(self, p):
        """Call frames at position p, innermost first: (position, name)."""
        out = []
        q = p
        while q >= 0:
            _f, _l, para, _c = self.where(q)
            out.append((q, para or self.prog or "?"))
            q = self.parent[q] if q <= self.n else -1
        return out

    def output_until(self, p):
        return "".join(self.out[j] for j in sorted(self.out) if j < p)

    def slot_label(self, s):
        it, k = self.slot_item.get(s, (None, None))
        if it is None:
            return self.slots[s]
        return it.short + (f"({k + 1})" if k is not None else "")

    def step_label(self, j):
        f, line, para, stmt = self.where(j)
        loc = f"line {line}" if line else "(no line)"
        return f"step {j}, {loc}" + (f" in {para}" if para else "") + \
            (f": {stmt}" if stmt else "")

    # -- byte images -----------------------------------------------------
    def leaf_bytes(self, lf, k, p):
        """GnuCOBOL's storage bytes of one leaf (element k) at position p."""
        size = lf.esize or 0
        if lf.area is not None and lf.area in self.area_slot:
            hexs = self.value(self.area_slot[lf.area], p)
            raw = bytes.fromhex(hexs)
            off = lf.off + (k or 0) * (lf.stride or size)
            return raw[off:off + size]
        text = self.value(lf.slot + (k or 0), p)
        return encode_value(lf, text, size)

    def item_bytes(self, it, p, sub=None):
        """(offset of the image within its 01 record, bytes, [(off, len,
        leaf label)]) for any item. sub picks one element of a table."""
        base = it.off or 0
        size = it.size or 0
        if it.occurs and sub is not None:
            base += (sub - 1) * (it.stride or it.esize or 0)
            size = it.esize or 0
        buf = bytearray(b" " * size)
        spans = []
        for lf in (it.leaves() if it.is_group else [it]):
            n = lf.occurs or 1
            for k in range(n):
                if lf.occurs and it.occurs and sub is not None:
                    if k != sub - 1:
                        continue
                elif not it.is_group and sub is not None and k != sub - 1:
                    continue
                off = (lf.off or 0) + k * (lf.stride or lf.esize or 0)
                b = self.leaf_bytes(lf, k if lf.occurs else None, p)
                rel = off - base
                if rel < 0 or rel >= size:
                    continue
                buf[rel:rel + len(b)] = b[:size - rel]
                spans.append((off, len(b), lf.short +
                              (f"({k + 1})" if lf.occurs else "")))
        spans.sort()
        return base, bytes(buf), spans


def encode_value(lf, text, size):
    """Encode a field's value text the way GnuCOBOL stores it."""
    if lf.type == "str" or lf.edit:
        b = text.encode("latin-1", "replace")
        return (b + b" " * size)[:size]
    try:
        v = decimal.Decimal(text.strip() or "0")
    except decimal.InvalidOperation:
        b = text.encode("latin-1", "replace")
        return (b + b" " * size)[:size]
    scaled = int((v * (10 ** (lf.dec or 0))).to_integral_value(
        rounding=decimal.ROUND_DOWN))
    neg = scaled < 0
    m = abs(scaled)
    if lf.usage == "comp3":
        nib = [0] * (size * 2)
        nib[-1] = 0x0F if not lf.signed else (0x0D if neg else 0x0C)
        for i in range(size * 2 - 2, -1, -1):
            nib[i] = m % 10
            m //= 10
        return bytes((nib[2 * i] << 4) | nib[2 * i + 1] for i in range(size))
    digits = str(m).zfill(size)[-size:] if size else ""
    b = bytearray(digits.encode("ascii"))
    if lf.signed and neg and size:
        b[-1] += 0x40
    return bytes(b)


def hexdump(base, data, spans, width=16):
    """Lines: offset, hex, text; then which field owns which bytes."""
    lines = []
    for i in range(0, len(data), width):
        chunk = data[i:i + width]
        hx = " ".join(f"{c:02x}" for c in chunk)
        tx = "".join(chr(c) if 32 <= c < 127 else "." for c in chunk)
        lines.append(f"  {base + i:04x}  {hx:<{width * 3}} {tx}")
    if spans:
        lines.append("  fields:")
        for off, n, name in spans:
            seg = data[off - base:off - base + n]
            lines.append(f"    {off:04x}+{n:<3} {name:<20} "
                         + " ".join(f"{c:02x}" for c in seg))
    return lines


def show(v):
    """A field's text for display: quoted when it has outer spaces."""
    return json.dumps(v, ensure_ascii=False)


# ---------------------------------------------------------------------------
# The debugger: a position in the run, breakpoints, both directions
# ---------------------------------------------------------------------------

class Session:
    def __init__(self, trace):
        self.t = trace
        self.pos = 0
        self.line_bps = {}           # (file index, line) -> True
        self.bp_pcs = set()
        self.watch = {}              # name -> [slots]
        if not trace.stop[0]:
            self.pos = self._next_stop(0)

    # -- breakpoints -----------------------------------------------------
    def file_index(self, path):
        if path is None:
            return 0
        n = os.path.normcase(os.path.abspath(path))
        if n in self.t.files:
            return self.t.files.index(n)
        base = os.path.basename(n)
        for i, f in enumerate(self.t.files):
            if os.path.basename(f) == base:
                return i
        return None

    def lines_with_code(self, fidx):
        return sorted({b["line"] for b in self.t.blocks.values()
                       if b.get("file") == fidx and b.get("line")})

    def set_breakpoints(self, path, lines):
        """Replace a file's breakpoints; returns [(requested, actual|None)]."""
        fidx = self.file_index(path)
        self.line_bps = {k: v for k, v in self.line_bps.items()
                         if k[0] != fidx}
        res = []
        code = self.lines_with_code(fidx) if fidx is not None else []
        for ln in lines:
            k = bisect.bisect_left(code, ln)
            actual = code[k] if k < len(code) and code[k] - ln <= 10 else None
            if actual is not None:
                self.line_bps[(fidx, actual)] = True
            res.append((ln, actual))
        self.bp_pcs = {pc for pc, b in self.t.blocks.items()
                       if (b.get("file"), b.get("line")) in self.line_bps}
        return res

    def set_watch(self, names):
        """Data breakpoints: names -> stop when any of their bytes change."""
        self.watch = {}
        for nm in names:
            it, sub = self.t.find(nm)
            self.watch[nm] = self.t.slots_of(it, sub)

    def _watch_slots(self):
        return [s for ss in self.watch.values() for s in ss]

    # -- motion ----------------------------------------------------------
    def _next_stop(self, p, depth=None):
        t = self.t
        q = p + 1
        while q < t.n and not (t.stop[q] and
                               (depth is None or t.depth[q] <= depth)):
            q += 1
        return min(q, t.n)

    def _prev_stop(self, p, depth=None):
        t = self.t
        q = p - 1
        while q > 0 and not (t.stop[q] and
                             (depth is None or t.depth_at(q) <= depth)):
            q -= 1
        return max(q, 0)

    def step(self, back=False):
        self.pos = self._prev_stop(self.pos) if back \
            else self._next_stop(self.pos)
        return "step"

    def next(self, back=False):
        d = self.t.depth_at(self.pos)
        self.pos = self._prev_stop(self.pos, d) if back \
            else self._next_stop(self.pos, d)
        return "step"

    def finish(self, back=False):
        d = self.t.depth_at(self.pos)
        if d == 0:
            self.pos = 0 if back else self.t.n
            if back and not self.t.stop[0]:
                self.pos = self._next_stop(0)
            return "step"
        self.pos = self._prev_stop(self.pos, d - 1) if back \
            else self._next_stop(self.pos, d - 1)
        return "step"

    def cont(self, back=False):
        """Run to the next (or previous) breakpoint or watched change.
        Returns (reason, detail)."""
        t, p = self.t, self.pos
        cands = []
        for pc in self.bp_pcs:
            ps = t.pos_of_pc.get(pc)
            if not ps:
                continue
            if back:
                k = bisect.bisect_left(ps, p)
                if k:
                    cands.append((ps[k - 1], "breakpoint", None))
            else:
                k = bisect.bisect_right(ps, p)
                if k < len(ps):
                    cands.append((ps[k], "breakpoint", None))
        for name, slots in self.watch.items():
            for s in slots:
                if back:
                    j = t.last_write(s, p)      # stop on the writer, before
                    if j is not None:
                        cands.append((j, "data breakpoint", (name, s, j)))
                else:
                    j = t.next_write(s, p)      # stop just after the write
                    if j is not None:
                        q = j + 1               # (on a statement with a line)
                        while q < t.n and not t.stop[q]:
                            q += 1
                        cands.append((q, "data breakpoint", (name, s, j)))
        if back:
            cands = [c for c in cands if c[0] < p]
            if cands:
                best = max(c[0] for c in cands)
                hit = [c for c in cands if c[0] == best]
                self.pos = best
                return hit[0][1], [c[2] for c in hit if c[2]]
            self.pos = 0 if t.stop[0] else self._next_stop(0)
            return "entry", None
        cands = [c for c in cands if c[0] > p]
        if cands:
            best = min(c[0] for c in cands)
            hit = [c for c in cands if c[0] == best]
            self.pos = best
            return hit[0][1], [c[2] for c in hit if c[2]]
        self.pos = t.n
        return "end", None

    def goto(self, p):
        self.pos = max(0, min(int(p), self.t.n))
        return "goto"

    # -- descriptions ----------------------------------------------------
    def status(self):
        t, p = self.t, self.pos
        if p >= t.n:
            return self.end_text()
        f, line, para, stmt = t.where(p)
        return (f"step {p}/{t.n}: line {line}" + (f" in {para}" if para else "")
                + (f", next: {stmt}" if stmt else ""))

    def end_text(self):
        t = self.t
        e = t.end
        if e["kind"] == "panic":
            f, line, para, stmt = t.where(t.n)
            lines = t.stderr.strip().splitlines()
            k = next((i for i, m in enumerate(lines) if "panicked" in m),
                     None)
            if k is not None:       # Rust: "thread 'main' panicked at ..."
                msg = lines[k + 1].strip() if k + 1 < len(lines) else ""
            else:
                msg = lines[-1].strip() if lines else ""
            return (f"the run crashed in line {line}" +
                    (f" ({para})" if para else "") +
                    (f": {msg}" if msg else ""))
        if e["kind"] == "trunc":
            return (f"the trace stops after {t.n} steps "
                    "(COBREWIND_MAX_STEPS)")
        if e["kind"] == "cut":
            return f"the trace ends after {t.n} steps (the run was killed?)"
        return f"the run ended after {t.n} steps (RETURN-CODE {e.get('rc', 0)})"

    def changed_by(self, j):
        """What step j's statement changed: [(slot label, old, new)]."""
        t = self.t
        out = []
        for s, new in t.step_w[j] if 0 <= j < t.n else []:
            if s in t.slot_item:
                out.append((t.slot_label(s), t.value(s, j), new))
        return out

    def who(self, name, limit=None):
        """Changes to `name` before the current position, newest first."""
        t = self.t
        it, sub = t.find(name)
        slots = t.slots_of(it, sub)
        ws = t.writes([s for s in slots if s in t.slot_item], self.pos)
        # one entry per step: a group change names its leaves
        steps = []
        for j, s, old, new in ws:
            if steps and steps[-1][0] == j:
                steps[-1][1].append((t.slot_label(s), old, new))
            else:
                steps.append((j, [(t.slot_label(s), old, new)]))
        return it, steps[:limit] if limit else steps

    def who_text(self, name, limit=10):
        it, steps = self.who(name, limit)
        t = self.t
        if not steps:
            vals = ", ".join(f"{t.slot_label(s)} = {show(t.init[s])}"
                             for s in t.slots_of(it)[:4])
            return [f"{it.short} has not changed since the run started "
                    f"(VALUE: {vals})"]
        lines = []
        for j, ch in steps:
            lines.append(t.step_label(j))
            for lab, old, new in ch:
                lines.append(f"    {lab}: {show(old)} -> {show(new)}")
        return lines

    def bytes_text(self, name):
        t = self.t
        it, sub = t.find(name)
        base, data, spans = t.item_bytes(it, self.pos, sub)
        head = (f"{it.short}{f'({sub})' if sub else ''}: {len(data)} bytes "
                f"at offset {base} of {it.root.short}")
        if it.area is not None:
            head += " (REDEFINES storage, exact)"
        return [head] + hexdump(base, data, spans)

    def value_text(self, name):
        t = self.t
        it, sub = t.find(name)
        if it.is_group:
            _b, data, _s = t.item_bytes(it, self.pos, sub)
            return show(data.decode("latin-1"))
        if it.occurs and sub is None:
            return "[" + ", ".join(show(t.value(it.slot + k, self.pos))
                                   for k in range(it.occurs)) + "]"
        return show(t.value(it.slot + ((sub or 1) - 1 if it.occurs else 0),
                            self.pos))

    def evaluate(self, expr):
        """The debug console: returns (text, moved)."""
        e = expr.strip()
        if not e:
            return "", False
        w = e.split(None, 1)
        cmd, arg = w[0].lower().lstrip(":"), (w[1] if len(w) > 1 else "")
        if cmd in ("who", "history") and arg:
            return "\n".join(self.who_text(arg, None if cmd == "history"
                                           else 10)), False
        if cmd == "bytes" and arg:
            return "\n".join(self.bytes_text(arg)), False
        if cmd in ("goto", "step") and arg.strip().isdigit():
            self.goto(int(arg))
            return self.status(), True
        if cmd == "changed":
            ch = self.changed_by(self.pos - 1)
            if not ch:
                return "the previous statement changed nothing", False
            return "\n".join(f"{a}: {show(b)} -> {show(c)}"
                             for a, b, c in ch), False
        if cmd == "where":
            return self.status(), False
        if cmd == "output":
            return self.t.output_until(self.pos) or "(no output yet)", False
        if cmd == "help":
            return HELP_EVAL, False
        return self.value_text(e), False


HELP_EVAL = """cobrewind console:
  NAME | NAME(3)    the value now (qualify with OF if the name repeats)
  who NAME          the last 10 changes before here: step, line, old -> new
  history NAME      every change before here
  bytes NAME        the record's bytes as GnuCOBOL lays them out
  changed           what the previous statement changed
  goto N            jump to step N
  output            what the program DISPLAYed up to here
  where             the position"""


# ---------------------------------------------------------------------------
# Command line: who / bytes / repl
# ---------------------------------------------------------------------------

def source_line(path, line):
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            for i, ln in enumerate(f, 1):
                if i == line:
                    return ln.rstrip("\n")
    except OSError:
        pass
    return ""


REPL_HELP = """commands (the reverse of each has an r or b in front):
  s / bs        step to the next / previous statement
  n / bn        step over PERFORMs, forward / backward
  fin / bfin    run until this paragraph returns / back to its PERFORM
  c / rc        continue forward / backward to a breakpoint or a watch
  b LINE        breakpoint at a line          d LINE   delete it
  watch NAME    stop when NAME changes        unwatch NAME
  p NAME        print a field                 who NAME / history NAME
  bytes NAME    the record's bytes            changed  what the last step changed
  bt            the PERFORM chain             l        source around here
  goto N        jump to step N                out      the program's output so far
  q             quit"""


def repl(sess, inp=sys.stdin, out=sys.stdout):
    t = sess.t

    def say(s=""):
        print(s, file=out)

    def here():
        if sess.pos >= t.n:
            say(sess.end_text())
            if t.end_pc is None:
                return
        f, line, para, stmt = t.where(sess.pos)
        if line:
            say(f"[{sess.pos}] {os.path.basename(f or '?')}:{line}  "
                f"{source_line(f, line).strip()}")

    say(f"cobrewind {__version__}: {t.prog}, {t.n} steps recorded. "
        "'help' lists the commands.")
    here()
    bps = set()
    while True:
        try:
            out.write("(rewind) ")
            out.flush()
            ln = inp.readline()
        except KeyboardInterrupt:
            break
        if not ln:
            break
        w = ln.strip().split(None, 1)
        if not w:
            continue
        c, a = w[0].lower(), (w[1] if len(w) > 1 else "")
        try:
            if c in ("q", "quit", "exit"):
                break
            elif c in ("h", "help", "?"):
                say(REPL_HELP)
            elif c in ("s", "step", "bs", "rs"):
                sess.step(back=c != "s" and c != "step")
                here()
            elif c in ("n", "next", "bn", "rn"):
                sess.next(back=c in ("bn", "rn"))
                here()
            elif c in ("fin", "finish", "bfin", "rfin"):
                sess.finish(back=c in ("bfin", "rfin"))
                here()
            elif c in ("c", "cont", "continue", "rc", "bc"):
                reason, hits = sess.cont(back=c in ("rc", "bc"))
                for name, s, j in hits or []:
                    say(f"{t.slot_label(s)} changed in {t.step_label(j)}: "
                        f"{show(t.value(s, j))} -> {show(t.value(s, j + 1))}")
                if reason == "entry":
                    say("at the start of the run")
                here()
            elif c in ("b", "break") and a:
                bps.add(int(a))
                res = sess.set_breakpoints(None, sorted(bps))
                for want, got in res:
                    if want == int(a):
                        say(f"breakpoint at line {got}" if got else
                            f"no statement at or after line {want}")
            elif c in ("d", "delete") and a:
                bps.discard(int(a))
                sess.set_breakpoints(None, sorted(bps))
            elif c == "watch" and a:
                names = list(sess.watch) + [a]
                sess.set_watch(names)
                say(f"watching {a}")
            elif c == "unwatch" and a:
                sess.set_watch([x for x in sess.watch if x.upper() != a.upper()])
            elif c in ("p", "print") and a:
                say(sess.value_text(a))
            elif c == "bt":
                for q, name in t.frames(sess.pos):
                    _f, line, _p, _s = t.where(q)
                    say(f"  {name} (line {line}, step {q})")
            elif c in ("l", "list"):
                f, line, _p, _s = t.where(sess.pos)
                if line:
                    for k in range(max(1, line - 4), line + 5):
                        src = source_line(f, k)
                        say(f"{'=>' if k == line else '  '} {k:5} {src}")
            elif c == "out":
                say(t.output_until(sess.pos).rstrip("\n"))
            else:
                txt, moved = sess.evaluate(ln.strip())
                say(txt)
                if moved:
                    here()
        except RewindError as e:
            say(f"error: {e}")
        except ValueError:
            say("error: that needs a number")


# ---------------------------------------------------------------------------
# Debug Adapter Protocol
# ---------------------------------------------------------------------------

class DapServer:
    """A Debug Adapter Protocol server for one recorded run. The run is
    recorded at launch; every request after that moves through the
    recording, so stepping back costs the same as stepping forward."""

    THREAD = 1

    def __init__(self, rfile, wfile):
        self.r = rfile
        self.w = wfile
        self.seq = 1
        self.lock = threading.Lock()
        self.sess = None
        self.refs = {}
        self.frames = {}
        self.seen_out = 0
        self.launch_args = {}
        self.stop_on_entry = True
        self.running = True

    # -- wire ------------------------------------------------------------
    def read(self):
        length = None
        while True:
            line = self.r.readline()
            if not line:
                return None
            line = line.decode("ascii", "replace").strip()
            if not line:
                if length is not None:
                    break
                continue
            k, _, v = line.partition(":")
            if k.strip().lower() == "content-length":
                length = int(v.strip())
        body = b""
        while len(body) < length:
            chunk = self.r.read(length - len(body))
            if not chunk:
                return None
            body += chunk
        return json.loads(body.decode("utf-8"))

    def send(self, msg):
        with self.lock:
            msg["seq"] = self.seq
            self.seq += 1
            data = json.dumps(msg).encode("utf-8")
            self.w.write(b"Content-Length: %d\r\n\r\n" % len(data) + data)
            self.w.flush()

    def respond(self, req, body=None, success=True, message=None):
        m = {"type": "response", "request_seq": req["seq"],
             "command": req["command"], "success": success}
        if body is not None:
            m["body"] = body
        if message:
            m["message"] = message
        self.send(m)

    def event(self, name, body=None):
        m = {"type": "event", "event": name}
        if body is not None:
            m["body"] = body
        self.send(m)

    def output(self, text, category="console"):
        self.event("output", {"category": category, "output": text})

    def serve(self):
        while self.running:
            req = self.read()
            if req is None:
                break
            if req.get("type") != "request":
                continue
            fn = getattr(self, "on_" + req["command"], None)
            try:
                if fn is None:
                    self.respond(req, success=False,
                                 message=f"{req['command']} is not supported")
                else:
                    fn(req, req.get("arguments") or {})
            except RewindError as e:
                self.respond(req, success=False, message=str(e))
            except Exception as e:     # keep the session alive
                self.respond(req, success=False,
                             message=f"{type(e).__name__}: {e}")

    # -- lifecycle -------------------------------------------------------
    def on_initialize(self, req, a):
        self.respond(req, {
            "supportsConfigurationDoneRequest": True,
            "supportsStepBack": True,
            "supportsDataBreakpoints": True,
            "supportsEvaluateForHovers": True,
            "supportsTerminateRequest": True,
            "supportsSteppingGranularity": False,
            "supportsGotoTargetsRequest": True,
            "supportsValueFormattingOptions": False,
            "exceptionBreakpointFilters": [],
        })

    def on_launch(self, req, a):
        self.launch_args = a
        self.stop_on_entry = a.get("stopOnEntry", True)
        if a.get("trace"):
            trace = a["trace"]
        else:
            prog = a.get("program")
            if not prog:
                raise RewindError("launch needs \"program\" (a .cbl file) "
                                  "or \"trace\" (a recorded .trace)")
            self.output(f"cobrewind: recording {os.path.basename(prog)}\n")
            trace, res = record(
                prog, outdir=a.get("outDir"), cobol2rust=a.get("cobol2rust"),
                rustc=a.get("rustc"), parser=a.get("parser"),
                stdin=a.get("stdin"), cwd=a.get("cwd"), args=a.get("args", []),
                max_steps=a.get("maxSteps"), env=a.get("env"),
                log=lambda s: self.output(f"cobrewind: {s}\n"))
            if res["stderr"].strip():
                self.output(res["stderr"], "stderr")
        self.sess = Session(Trace(trace))
        t = self.sess.t
        self.output(f"cobrewind: {t.n} steps recorded; {self.sess.end_text()}"
                    ". Step back with the reverse buttons; type 'help' in "
                    "this console.\n")
        self.respond(req)
        self.event("initialized")

    def on_attach(self, req, a):
        self.on_launch(req, a)

    def on_configurationDone(self, req, a):
        self.respond(req)
        if self.stop_on_entry:
            self.stopped("entry")
        else:
            self._move(lambda: self.sess.cont())

    def on_disconnect(self, req, a):
        self.respond(req)
        self.running = False

    def on_terminate(self, req, a):
        self.respond(req)
        self.event("terminated")

    def on_threads(self, req, a):
        self.respond(req, {"threads": [{"id": self.THREAD,
                                        "name": self.sess.t.prog or "COBOL"
                                        if self.sess else "COBOL"}]})

    # -- breakpoints -----------------------------------------------------
    def on_setBreakpoints(self, req, a):
        src = a.get("source") or {}
        lines = [b["line"] for b in a.get("breakpoints") or []]
        if self.sess is None:
            self.respond(req, {"breakpoints": [
                {"verified": False, "line": ln} for ln in lines]})
            return
        res = self.sess.set_breakpoints(src.get("path"), lines)
        self.respond(req, {"breakpoints": [
            {"verified": got is not None, "line": got or want,
             **({} if got else {"message": "no statement here"})}
            for want, got in res]})

    def on_setExceptionBreakpoints(self, req, a):
        self.respond(req, {"breakpoints": []})

    def on_dataBreakpointInfo(self, req, a):
        # the Variables view's names are item names, "WS-AMT(3)" for an
        # element; "<bytes>" and the like are not items
        key = a.get("name")
        try:
            if key:
                self.sess.t.find(key)
        except RewindError:
            key = None
        if not key:
            self.respond(req, {"dataId": None,
                               "description": "not a COBOL data item"})
            return
        self.respond(req, {"dataId": key, "description": f"{key} changes",
                           "accessTypes": ["write"], "canPersist": True})

    def on_setDataBreakpoints(self, req, a):
        names = [b["dataId"] for b in a.get("breakpoints") or []]
        ok = []
        for nm in names:
            try:
                self.sess.t.find(nm)
                ok.append(nm)
            except RewindError:
                pass
        self.sess.set_watch(ok)
        self.respond(req, {"breakpoints": [{"verified": nm in ok}
                                           for nm in names]})

    # -- motion ----------------------------------------------------------
    def _move(self, fn):
        r = fn()
        reason, hits = (r if isinstance(r, tuple) else (r, None))
        self.stopped(reason, hits)

    def stopped(self, reason, hits=None):
        t, p = self.sess.t, self.sess.pos
        if p > self.seen_out:
            text = "".join(t.out[j] for j in sorted(t.out)
                           if self.seen_out <= j < p)
            if text:
                self.output(text, "stdout")
            self.seen_out = p
        desc = None
        if hits:
            parts = []
            for name, s, j in hits:
                parts.append(f"{t.slot_label(s)}: {show(t.value(s, j))} -> "
                             f"{show(t.value(s, j + 1))} ({t.step_label(j)})")
            desc = "; ".join(parts)
            self.output("cobrewind: " + desc + "\n")
        if reason == "end" or p >= t.n:
            desc = self.sess.end_text()
            self.output(f"cobrewind: {desc}\n")
            if t.end.get("kind") == "panic":
                reason = "exception"
            elif reason == "end":
                reason = "step"
        body = {"reason": reason if reason in (
            "step", "breakpoint", "exception", "pause", "entry", "goto",
            "data breakpoint") else "step",
            "threadId": self.THREAD, "allThreadsStopped": True}
        if desc:
            body["description"] = desc[:200]
            body["text"] = desc
        self.event("stopped", body)

    def on_continue(self, req, a):
        self.respond(req, {"allThreadsContinued": True})
        self._move(lambda: self.sess.cont())

    def on_reverseContinue(self, req, a):
        self.respond(req)
        self._move(lambda: self.sess.cont(back=True))

    def on_next(self, req, a):
        self.respond(req)
        self._move(lambda: self.sess.next())

    def on_stepIn(self, req, a):
        self.respond(req)
        self._move(lambda: self.sess.step())

    def on_stepOut(self, req, a):
        self.respond(req)
        self._move(lambda: self.sess.finish())

    def on_stepBack(self, req, a):
        self.respond(req)
        self._move(lambda: self.sess.step(back=True))

    def on_pause(self, req, a):
        self.respond(req)
        self.stopped("pause")

    def on_gotoTargets(self, req, a):
        """Run to a line: the next time it runs, or the last time before."""
        t, line = self.sess.t, a.get("line")
        fidx = self.sess.file_index((a.get("source") or {}).get("path"))
        pcs = {pc for pc, b in t.blocks.items()
               if b.get("file") == fidx and b.get("line") == line}
        targets = []
        p = self.sess.pos
        nxt = [q for pc in pcs for q in t.pos_of_pc.get(pc, ())]
        after = [q for q in nxt if q > p]
        before = [q for q in nxt if q < p]
        if after:
            targets.append({"id": min(after), "label":
                            f"next time line {line} runs (step {min(after)})",
                            "line": line})
        if before:
            targets.append({"id": max(before), "label":
                            f"last time line {line} ran (step {max(before)})",
                            "line": line})
        self.respond(req, {"targets": targets})

    def on_goto(self, req, a):
        self.respond(req)
        self._move(lambda: self.sess.goto(a["targetId"]))

    # -- state -----------------------------------------------------------
    def on_stackTrace(self, req, a):
        t, p = self.sess.t, self.sess.pos
        frames = []
        self.frames = {}
        for k, (q, name) in enumerate(t.frames(p)):
            f, line, para, stmt = t.where(q)
            fid = k + 1
            self.frames[fid] = q
            label = name
            if k == 0 and p >= t.n:
                label += " (crashed here)" if t.end_pc is not None \
                    else " (run ended)"
            fr = {"id": fid, "name": label, "line": line or 0, "column": 1}
            if f:
                fr["source"] = {"name": os.path.basename(f), "path": f}
            frames.append(fr)
        start = a.get("startFrame", 0)
        levels = a.get("levels") or len(frames)
        self.respond(req, {"stackFrames": frames[start:start + levels],
                           "totalFrames": len(frames)})

    def _ref(self, node):
        self.refs[len(self.refs) + 1] = node
        return len(self.refs)

    def on_scopes(self, req, a):
        if a.get("frameId") == 1 or not self.refs:
            self.refs = {}
        scopes = [{"name": "Data", "variablesReference": self._ref(("data",)),
                   "expensive": False}]
        p = self.sess.pos
        if p > 0:
            scopes.insert(0, {"name": "Changed by the last step",
                              "variablesReference": self._ref(("changed",)),
                              "expensive": False})
        self.respond(req, {"scopes": scopes})

    def _var(self, it, sub=None, label=None):
        """A Variables-view entry for item it (element sub of a table)."""
        t, p = self.sess.t, self.sess.pos
        name = label or (it.short + (f"({sub})" if sub else ""))
        expr = it.short + (f"({sub})" if sub else "")
        v = {"name": name, "evaluateName": expr, "type": it.describe(),
             "variablesReference": 0}
        if it.is_group:
            if it.occurs and sub is None:
                v["value"] = f"[{it.occurs} elements]"
                v["variablesReference"] = self._ref(("table", it.idx))
            else:
                _b, data, _s = t.item_bytes(it, p, sub)
                v["value"] = show(data.decode("latin-1"))
                v["variablesReference"] = self._ref(("item", it.idx, sub))
        elif it.occurs and sub is None:
            v["value"] = f"[{it.occurs} elements]"
            v["variablesReference"] = self._ref(("table", it.idx))
        else:
            s = it.slot + ((sub - 1) if (it.occurs and sub) else 0)
            v["value"] = show(t.value(s, p))
        return v

    def on_variables(self, req, a):
        t, p = self.sess.t, self.sess.pos
        node = self.refs.get(a["variablesReference"])
        out = []
        if node is None:
            pass
        elif node[0] == "data":
            for it in t.roots:
                if it.special:
                    continue
                out.append(self._var(it))
            for it in t.roots:
                if it.special:
                    out.append(self._var(it))
        elif node[0] == "changed":
            for lab, old, new in self.sess.changed_by(p - 1):
                out.append({"name": lab, "value": f"{show(old)} -> {show(new)}",
                            "evaluateName": lab, "variablesReference": 0})
            if not out:
                out.append({"name": "(nothing)", "value": "the last step "
                            "changed no field", "variablesReference": 0})
        elif node[0] == "table":
            it = t.items[node[1]]
            for k in range(1, it.occurs + 1):
                out.append(self._var(it, k))
        elif node[0] == "item":
            it, sub = t.items[node[1]], node[2]
            for c in it.children:
                if c.is_group and c.occurs:
                    out.append(self._var(c))
                elif not c.is_group and c.occurs and it.occurs and sub:
                    out.append(self._var(c, sub, label=c.short))
                else:
                    out.append(self._var(c, sub if (c.is_group and sub)
                                         else None))
            if it.parent is None or sub is None:
                out.append({"name": "<bytes>", "value": self._bytes_value(it,
                                                                         sub),
                            "variablesReference": self._ref(("bytes", it.idx,
                                                             sub))})
        elif node[0] == "bytes":
            it, sub = t.items[node[1]], node[2]
            base, data, spans = t.item_bytes(it, p, sub)
            for off, n, name in spans:
                seg = data[off - base:off - base + n]
                out.append({"name": f"{off:04x}+{n} {name}",
                            "value": " ".join(f"{c:02x}" for c in seg),
                            "variablesReference": 0})
        self.respond(req, {"variables": out})

    def _bytes_value(self, it, sub):
        _b, data, _s = self.sess.t.item_bytes(it, self.sess.pos, sub)
        hx = data.hex()
        return (hx[:96] + "...") if len(hx) > 96 else hx

    def on_evaluate(self, req, a):
        expr = a.get("expression", "")
        ctx = a.get("context")
        if ctx == "hover":
            try:
                it, sub = self.sess.t.find(expr)
            except RewindError:
                self.respond(req, success=False, message="not a data item")
                return
            val = self.sess.value_text(expr)
            ch = self.sess.who_text(expr, 1)
            self.respond(req, {"result": f"{val}  ({ch[0].strip()})",
                               "variablesReference": 0})
            return
        text, moved = self.sess.evaluate(expr)
        self.respond(req, {"result": text, "variablesReference": 0})
        if moved:
            self.stopped("goto")

    def on_source(self, req, a):
        path = (a.get("source") or {}).get("path")
        if path and os.path.exists(path):
            with open(path, encoding="utf-8", errors="replace") as f:
                self.respond(req, {"content": f.read()})
        else:
            self.respond(req, success=False, message="no source")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def _trace_arg(path):
    if path.endswith((".cbl", ".cob", ".CBL", ".COB")):
        stem = os.path.splitext(os.path.basename(path))[0]
        cand = os.path.join(os.path.dirname(os.path.abspath(path)),
                            ".cobrewind", stem + ".trace")
        if os.path.exists(cand):
            return cand
        raise RewindError(f"no recording of {path}: run `cobrewind record "
                          f"{path}` first")
    return path


def main(argv=None):
    ap = argparse.ArgumentParser(
        prog="cobrewind", description="A time-travel debugger for COBOL "
        "(records runs with cobol2rust --trace).")
    ap.add_argument("--version", action="version",
                    version=f"cobrewind {__version__}")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def rec_opts(p):
        p.add_argument("source", help="COBOL source (.cbl)")
        p.add_argument("-o", "--outdir", help="where the build and the trace "
                       "go (default: .cobrewind/ beside the source)")
        p.add_argument("--cobol2rust", help="cobol2rust.py (default: "
                       "$COBREWIND_COBOL2RUST, PATH, ../cobol2rust)")
        p.add_argument("--rustc", help="rustc command (default: "
                       "$COBOL2RUST_RUSTC or rustc)")
        p.add_argument("--parser", choices=("auto", "cobfront", "legacy"))
        p.add_argument("--stdin", help="file the program reads (ACCEPT)")
        p.add_argument("--max-steps", type=int)
        p.add_argument("args", nargs="*", help="program arguments")

    p = sub.add_parser("record", help="compile with --trace, run, keep the "
                       "trace")
    rec_opts(p)
    p = sub.add_parser("run", help="record, then open the repl")
    rec_opts(p)
    p = sub.add_parser("repl", help="step through a recorded run")
    p.add_argument("trace", help=".trace file (or the .cbl, once recorded)")
    p = sub.add_parser("who", help="who changed a field, and from what")
    p.add_argument("trace")
    p.add_argument("name")
    p.add_argument("--at", type=int, help="only changes before this step "
                   "(default: the whole run)")
    p.add_argument("--all", action="store_true", help="every change, not "
                   "just the last 10")
    p = sub.add_parser("bytes", help="a record's bytes at a step")
    p.add_argument("trace")
    p.add_argument("name")
    p.add_argument("--at", type=int, help="step (default: the end)")
    sub.add_parser("dap", help="Debug Adapter Protocol on stdin/stdout")
    args = ap.parse_args(argv)

    try:
        if args.cmd == "dap":
            DapServer(sys.stdin.buffer, sys.stdout.buffer).serve()
            return 0
        if args.cmd in ("record", "run"):
            trace, res = record(
                args.source, args.outdir, args.cobol2rust, args.rustc,
                args.parser, args.stdin, None, args.args, args.max_steps,
                log=lambda s: print(f"cobrewind: {s}", file=sys.stderr))
            sys.stdout.write(res["stdout"])
            sys.stderr.write(res["stderr"])
            t = Trace(trace)
            print(f"cobrewind: {t.n} steps recorded in "
                  f"{os.path.relpath(trace)}; {Session(t).end_text()}",
                  file=sys.stderr)
            if args.cmd == "run":
                repl(Session(t))
            return 0
        t = Trace(_trace_arg(args.trace))
        sess = Session(t)
        if args.cmd == "repl":
            repl(sess)
        elif args.cmd == "who":
            sess.goto(t.n if args.at is None else args.at)
            for ln in sess.who_text(args.name, None if args.all else 10):
                print(ln)
        elif args.cmd == "bytes":
            sess.goto(t.n if args.at is None else args.at)
            for ln in sess.bytes_text(args.name):
                print(ln)
        return 0
    except RewindError as e:
        print(f"cobrewind: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
