import { $, $$, esc, cobol, json } from "./kit.js";

const site = await json("data/site.json"), { steps, writes, fields, record } = site;
$("[data-commit]").textContent = site.commit.slice(0, 7);
$("[data-commit]").href = `https://github.com/cobolverse/cobrewind/commit/${site.commit}`;
$("#who").textContent = `$ cobrewind who examples/ledger.cbl WS-TOTAL\n${site.who}`;
$("#src").innerHTML = cobol(site.source);
$("#fields").innerHTML = fields.map((f) => `<button data-f="${esc(f)}" aria-pressed="false"><span>${esc(f)}</span><span class="v"></span></button>`).join("");
$("#scrub").max = steps.length - 1;

let at = steps.length - 1, chosen = null, timer = null;
const calm = matchMedia("(prefers-reduced-motion: reduce)").matches;

function show(i) {
  at = Math.max(0, Math.min(steps.length - 1, i));
  const s = steps[at];
  $("#count").textContent = s.end ? "END" : `STEP ${String(s.step).padStart(2, "0")} OF ${steps.at(-1).step}`;
  $("#src .now")?.classList.remove("now");
  const row = $(`#src [data-l="${s.line}"]`), box = $("#src");
  if (row) {
    row.classList.add("now");
    if (row.offsetTop < box.scrollTop + 30 || row.offsetTop > box.scrollTop + box.clientHeight - 60) box.scrollTop = row.offsetTop - box.clientHeight / 2;
  }
  $("#out").textContent = s.out || " ";
  $$("#fields button").forEach((b, f) => {
    const v = $(".v", b);
    v.textContent = s.values[f].trim() || "spaces";
    v.classList.toggle("new", at > 0 && steps[at - 1].values[f] !== s.values[f]);
  });
  $("#scrub").value = at;
  $("#scrub").setAttribute("aria-valuetext", `step ${s.step}, line ${s.line}`);
  const bytes = s.bytes.match(/../g), start = record.spans[0][0];
  $("#hex").innerHTML = record.spans.map(([off, len, name]) => `<div class="f"><div>${bytes.slice(off - start, off - start + len).join(" ")}</div><small>${esc(name)}</small></div>`).join("");
}

function halt() {
  clearInterval(timer); timer = null;
  $("#mode").textContent = "STOP";
  $("#tv").classList.remove("reverse");
  $$(".keys .on").forEach((b) => b.classList.remove("on"));
}

/** Move one statement at a time until the end of the tape or `to`. */
function run(by, to = by < 0 ? 0 : steps.length - 1, then) {
  halt();
  if (calm) { show(to); then?.(); return; }
  $("#mode").textContent = by < 0 ? "REW" : "PLAY";
  $("#tv").classList.toggle("reverse", by < 0);
  $(by < 0 ? "#rew" : "#play").classList.add("on");
  const each = then ? Math.max(60, Math.min(220, 900 / Math.max(1, Math.abs(to - at)))) : 320;
  timer = setInterval(() => {
    if (by < 0 ? at <= to : at >= to) { halt(); then?.(); } else show(at + by);
  }, each);
}

function choose(name) {
  chosen = name;
  $$("#fields button").forEach((b) => b.setAttribute("aria-pressed", b.dataset.f === name));
  $("#ticks").innerHTML = writes[name].map((w) => `<i style="left:${(100 * steps.findIndex((s) => s.step === w.step)) / (steps.length - 1)}%"></i>`).join("");
  const w = writes[name].find((w) => w.step < steps[at].step);
  if (!w) {
    $("#why").textContent = writes[name].length ? `Nothing before this point changed ${name}. The marks on the tape are its changes.` : `Nothing in this run changed ${name}.`;
    return;
  }
  $("#why").textContent = "";
  const v = (x) => x.trim() || "spaces";
  run(-1, steps.findIndex((s) => s.step === w.step), () => {
    $("#why").innerHTML = `<b>Line ${w.line}, in ${esc(w.para)}.</b> It is about to change ${esc(name)} from ${esc(v(w.old))} to ${esc(v(w.new))}. Choose ${esc(name)} again for the change before that.`;
  });
}

$("#fields").addEventListener("click", (e) => { const b = e.target.closest("button"); if (b) choose(b.dataset.f); });
const key = (id, fn) => $(id).addEventListener("click", () => { halt(); $("#why").textContent = ""; fn(); });
key("#start", () => show(0));
key("#back", () => show(at - 1));
key("#next", () => show(at + 1));
key("#stop", () => {});
key("#rew", () => run(-1));
key("#play", () => { if (at === steps.length - 1) show(0); run(1); });
$("#scrub").addEventListener("input", (e) => { halt(); $("#why").textContent = ""; show(+e.target.value); });
show(at);
