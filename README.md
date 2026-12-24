# cobrewind

**[cobolverse.github.io/cobrewind](https://cobolverse.github.io/cobrewind/)**: rewind a real recording of the program below.

A time-travel debugger for COBOL. Run the program once, then move through
the recorded run in both directions: step back, run backward to a
breakpoint, or ask **"who last changed WS-TOTAL, and from what?"**

```console
$ cobrewind record examples/ledger.cbl
account 1042 ACME
total: +0000539.99
cobrewind: 30 steps recorded in examples/.cobrewind/ledger.trace; the run ended after 30 steps (RETURN-CODE 0)

$ cobrewind who examples/ledger.cbl WS-TOTAL
step 23, line 41 in LARGE-ACCOUNT-FEE: SUBTRACT ... FROM
    WS-TOTAL: "564.99" -> "539.99"
step 17, line 34 in ADD-ALL: ADD ... TO
    WS-TOTAL: "465.00" -> "564.99"
...

$ cobrewind bytes examples/ledger.cbl WS-ACCOUNT
WS-ACCOUNT: 16 bytes at offset 0 of WS-ACCOUNT
  0000  31 30 34 32 41 43 4d 45 20 20 20 20 00 53 99 9c  1042ACME    .S..
  fields:
    0000+4   WS-ID                31 30 34 32
    0004+8   WS-NAME              41 43 4d 45 20 20 20 20
    000c+4   WS-BAL               00 53 99 9c
```

In VS Code, with the [cobls](https://github.com/cobolverse/cobls) extension,
the debug toolbar's reverse buttons work on COBOL, *Break on Value Change*
plus *Reverse Continue* lands on the statement that last changed a field,
and every 01 record shows its bytes.

## How it works

1. [cobol2rust](https://github.com/cobolverse/cobol2rust) `--trace` compiles the
   program to Rust with a recorder in it. With `COBREWIND_TRACE=<file>` set,
   the program writes one JSON line per statement it runs: the statement,
   the PERFORM depth, every field the statement changed (new value as text)
   and what it DISPLAYed. Beside the Rust it writes `<prog>.rewind.json`:
   statement-to-line map, paragraphs, and each item's byte layout.
2. `cobrewind record` builds that program, runs it once, and keeps the trace.
3. Everything after that reads the recording. Position *p* is "about to run
   statement *p*"; a field's value there is the last write before *p*
   (one binary search per field), so going back costs the same as going
   forward, and the program never runs twice.

Design choices:

- **Record, then replay** (like `rr`), not a live debugger with undo. The
  run is deterministic in the recording: output, ACCEPT FROM DATE and the
  exit status are what they were.
- **One step per statement.** cobol2rust compiles each statement to one
  block of a state machine; the recorder sits at the top of the dispatch
  loop and compares every field with a shadow copy, so no store site in
  the compiler had to change and nothing a statement does is missed,
  including REDEFINES aliasing.
- **Values as text, bytes rebuilt.** Fields are recorded as their value
  text (`"564.99"`, `"ACME    "`). `bytes` encodes them the way GnuCOBOL
  stores them (zoned DISPLAY with overpunch signs, COMP-3), and the tests
  check that against `cobc`. A record that uses REDEFINES is recorded as
  its actual bytes too, so its byte map is exact.
- **Stops are statements with a line.** Paragraph-end bookkeeping blocks
  are recorded but skipped when stepping.

## Install

Needs Python 3.9+ (standard library only),
[cobol2rust](https://github.com/cobolverse/cobol2rust) with `--trace`, and
`rustc`.

```sh
git clone https://github.com/cobolverse/cobol2rust
git clone https://github.com/cobolverse/cobrewind
export COBREWIND_COBOL2RUST=$PWD/cobol2rust/cobol2rust.py   # or cobol2rust.py on PATH, or a ../cobol2rust beside cobrewind
ln -s $PWD/cobrewind/cobrewind.py ~/.local/bin/cobrewind
```

cobol2rust reads COBOL with [cobfront](https://github.com/cobolverse/cobfront)
when it is installed (`cobol2rust/tools/get-cobfront.sh`), and with its
built-in parser otherwise.

## Command line

| Command | What it does |
|---|---|
| `cobrewind record PROG.cbl [--stdin FILE] [args]` | build with `--trace`, run once, keep `.cobrewind/PROG.trace` beside the source |
| `cobrewind who TRACE NAME [--at STEP] [--all]` | changes to a field (or a group's fields), newest first: step, line, paragraph, old -> new |
| `cobrewind bytes TRACE NAME [--at STEP]` | the item's storage bytes, and which field owns which |
| `cobrewind repl TRACE` | step through the run (below) |
| `cobrewind run PROG.cbl` | `record`, then `repl` |
| `cobrewind dap` | Debug Adapter Protocol on stdin/stdout |

`TRACE` is a `.trace` file, or the `.cbl` once it has been recorded. A name
can be qualified (`WS-ID OF WS-ACCOUNT`) and subscripted (`WS-AMT(4)`).
`record` also takes `--outdir`, `--cobol2rust`, `--rustc`, `--parser`
and `--max-steps`.

### The repl

```
s / bs        step to the next / previous statement
n / bn        step over PERFORMs, forward / backward
fin / bfin    run until this paragraph returns / back to its PERFORM
c / rc        continue forward / backward to a breakpoint or a watch
b LINE        breakpoint              watch NAME   stop when NAME changes
p NAME        print                   who NAME     its changes before here
bytes NAME    the record's bytes      changed      what the last step changed
bt            the PERFORM chain       l            source around here
goto N        jump to step N          out          the program's output so far
```

A watch stops just after the change going forward, and on the statement
that made it (old value still in place) going backward.

### VS Code

Install the cobls extension (its CI builds a `.vsix`), then set
`cobls.cobrewind.path` to `cobrewind.py` and, unless cobrewind finds it by
itself, `cobls.cobrewind.cobol2rust`. F5 in a COBOL file records and
debugs it; a `launch.json` entry looks like this:

```json
{
  "type": "cobrewind",
  "request": "launch",
  "name": "cobrewind: record and debug",
  "program": "${file}",
  "stdin": "${workspaceFolder}/input.txt",
  "stopOnEntry": true
}
```

The Debug Console takes `who NAME`, `history NAME`, `bytes NAME`,
`changed`, `goto N`, `output` and plain field names. Hovering a field shows
its value and the last statement that set it. The Variables view has a
*Changed by the last step* scope (old -> new).

Other DAP clients (nvim-dap, ...) can run `cobrewind dap` the same way;
the launch arguments are `program` or `trace`, `stdin`, `args`, `cwd`,
`env`, `stopOnEntry`, `outDir`, `cobol2rust`, `rustc`, `parser` and
`maxSteps`.

## Trace format

```
{"t":"hdr","v":1,"prog":"LEDGER"}
{"t":"init","w":[[0,"0.00"],[1,"0"],...]}          every slot's starting value
{"t":"s","pc":9,"d":1,"w":[[0,"120.50"]]}          one statement: block id, PERFORM depth, writes
{"t":"s","pc":26,"d":0,"w":[],"o":"total: ...\n"}  ... and what it DISPLAYed
{"t":"end","rc":0}                                 or {"t":"panic","pc":N} / {"t":"trunc"}
```

A slot is one elementary item, or one element of a table, or the bytes of
a REDEFINES record (`<area K>`, hex). `PROG.rewind.json` names the slots
and maps block ids to source lines. `COBREWIND_MAX_STEPS` (default
5,000,000) caps a recording; the trace then ends with `trunc`.

## Limits

- Programs that cobol2rust's **classic backend** compiles: one program per
  run. The machine backend (CALL between programs) has no `--trace` yet.
- File contents are not recorded; FD records are, like any other field.
- A recording is one JSON line per statement. Loading takes a few seconds
  per million statements.
- With cobol2rust's built-in parser (no cobfront), line numbers in a
  program that uses COPY are those of the expanded text.

## Tests

```sh
python -m unittest discover -s tests -v
```

They record real runs (cobol2rust and rustc needed). With GnuCOBOL's `cobc`
installed they also check the byte maps against `cobc`'s storage, and one
test drives `cobrewind dap` over the protocol: breakpoint, data breakpoint,
reverse continue, step back, `who`.

## License

MIT
