#!/usr/bin/env python3
"""Build the GitHub Pages site: python3 site/build.py [--out _site]

Records examples/ledger.cbl with cobrewind, then asks cobrewind what the program looked
like at every step, so the page can move through the recording. Needs cobol2rust and rustc.
"""
import argparse
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile

HERE = pathlib.Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
import cobrewind  # noqa: E402

PAGE = ["index.html", "kit.css", "theme.css", "kit.js", "app.js", "fonts"]
RECORD = "WS-ACCOUNT"
MYSTERY = "WS-TOTAL"


def snapshot(t, p, fields, record):
    _, line, para, stmt = t.where(p)
    offset, image, _ = t.item_bytes(record, p)
    return {
        "step": p, "line": line, "stmt": stmt, "end": p == t.n,
        "stack": [{"para": name, "line": t.where(at)[1]} for at, name in t.frames(p)],
        "values": [t.value(slot, p) for slot, _ in fields],
        "bytes": image.hex(), "out": t.output_until(p),
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="_site")
    out = pathlib.Path(ap.parse_args().out).resolve()
    shutil.rmtree(out, ignore_errors=True)
    (out / "data").mkdir(parents=True)
    for name in PAGE:
        (shutil.copytree if (HERE / name).is_dir() else shutil.copy)(HERE / name, out / name)

    with tempfile.TemporaryDirectory() as tmp:
        shutil.copy(ROOT / "examples/ledger.cbl", tmp)
        path, _ = cobrewind.record(f"{tmp}/ledger.cbl")
        t = cobrewind.Trace(path)
        fields = [(s, t.slot_label(s)) for s in range(len(t.slots)) if t.slots[s] != "RETURN-CODE"]
        record = t.find(RECORD)
        record = record[0] if isinstance(record, tuple) else record
        steps = [snapshot(t, p, fields, record) for p in range(t.n + 1) if t.stop[p]]
        writes = {label: [{"step": j, "old": old, "new": new, "line": t.where(j)[1], "para": t.where(j)[2]}
                          for j, _, old, new in t.writes([slot])] for slot, label in fields}
        who = cobrewind.Session(t)
        who.pos = t.n
        answer = "\n".join(who.who_text(MYSTERY))
        spans = t.item_bytes(record, 0)[2]
    assert writes[MYSTERY][0]["new"] == "539.99", "the demo's story has changed: " + str(writes[MYSTERY][0])

    commit = subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    (out / "data/site.json").write_text(json.dumps({
        "commit": commit, "source": (ROOT / "examples/ledger.cbl").read_text(), "fields": [label for _, label in fields],
        "steps": steps, "writes": writes, "who": answer, "record": {"name": RECORD, "spans": spans}}))
    print(f"built {out}: {len(steps)} stops")


if __name__ == "__main__":
    main()
