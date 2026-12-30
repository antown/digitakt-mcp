"""Generate one self-contained, manual SONG EDIT guide. No MIDI or web access."""

import argparse
import json
import os
import secrets
import stat
from datetime import date
from pathlib import Path

from . import direct
from .transfer import prepare

_OUTPUT = "SONG EDIT.html"


def _render(manifest: str) -> str:
    plan = prepare(manifest)
    acts = [direct._guide(plan, i) for i in range(1, len(plan.songs) + 1)]
    if prepare(manifest).manifest_sha256 != plan.manifest_sha256:
        raise ValueError("Transfer.sha256 changed while preparing the guide.")
    # Only include the manual fields. No audio, SysEx, absolute paths or operator settings.
    data = {
        "name": plan.audio_dir.parent.name,
        "digest": plan.manifest_sha256,
        "acts": [
            {
                "act": act["act"],
                "end": act["end"],
                "rows": [
                    {k: row[k] for k in ("row", "bank", "pattern", "bpm", "length", "repeat", "muted_trigs")}
                    for row in act["rows"]
                ],
            }
            for act in acts
        ],
    }
    encoded = json.dumps(data, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    template = _HTML.replace("__CREATED__", date.today().strftime("%d.%m.%Y"))
    return template.replace("__SONG_DATA__", encoded.replace("<", r"\u003c"))


def _write(root: Path, data: bytes, replace: bool):
    flags = os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW
    directory = os.open(root, flags)
    try:
        for folder in ("work", "digitakt-transfer"):
            try:
                os.mkdir(folder, mode=0o700, dir_fd=directory)
            except FileExistsError:
                pass
            child = os.open(folder, flags, dir_fd=directory)
            os.close(directory)
            directory = child
        try:
            target = os.stat(_OUTPUT, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            target = None
        if target and not stat.S_ISREG(target.st_mode):
            raise ValueError("Expected a regular SONG EDIT.html without symlinks.")
        if target and not replace:
            raise FileExistsError("SONG EDIT.html already exists. Use --replace to regenerate it.")
        # Exclusive creation for new sheets. Stage an explicit replacement until fully written.
        name = f".song-edit-{secrets.token_hex(12)}.tmp" if target else _OUTPUT
        fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_WRONLY, 0o600, dir_fd=directory)
        try:
            with os.fdopen(fd, "wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            if target:
                os.replace(name, _OUTPUT, src_dir_fd=directory, dst_dir_fd=directory)
        except BaseException:
            os.unlink(name, dir_fd=directory)
            raise
    finally:
        os.close(directory)


def generate(manifest: str, *, replace: bool = False) -> Path:
    """Verify all acts twice against the transfer digest before publishing the local page."""
    root = Path(os.environ.get("DIGITAKT_ROOT", ""))
    if not root.is_absolute() or root.is_symlink() or type(replace) is not bool:
        raise ValueError("Expected an absolute DIGITAKT_ROOT directory and a boolean replace flag.")
    root = root.resolve(strict=True)
    source = root / manifest
    if Path(manifest).is_absolute() or ".." in Path(manifest).parts or source.resolve(strict=True) != source:
        raise ValueError("Expected a root-relative manifest without symlinks.")
    _write(root, _render(manifest).encode("utf-8"), replace)
    return root / "work" / "digitakt-transfer" / _OUTPUT


def main():
    parser = argparse.ArgumentParser(description="Собрать локальную памятку для ручного ввода SONG EDIT.")
    parser.add_argument("manifest", metavar="Transfer.sha256")
    parser.add_argument("--replace", action="store_true", help="Заменить существующий SONG EDIT.html.")
    args = parser.parse_args()
    try:
        print(generate(args.manifest, replace=args.replace))
    except (ValueError, OSError) as exc:
        parser.error(str(exc))


_HTML = r"""<!doctype html>
<html lang="ru"><head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
<title>SONG EDIT · Digitakt Mk1</title>
<style>
:root{color-scheme:dark;--bg:#181b20;--surface:#252930;--key:#343941;--ink:#f4f1e9;--dim:#b7c0ca;
 --line:#424850;--amber:#ffc065;--ok:#9bddc1;--mute:#ff927e;--mono:Menlo,Consolas,monospace}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);font:16px/1.4 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
 font-variant-numeric:tabular-nums}
main{width:min(1280px,96%);margin:auto;padding:clamp(12px,2vh,28px) 0}
header,footer,.line,.actions,.summary,.stats{display:flex;align-items:center;gap:12px}
header,footer,.line{justify-content:space-between}
h1,h2,p{margin:0}
h1{font-size:clamp(18px,2vw,24px);font-weight:550;overflow-wrap:anywhere}
h1 span{color:var(--amber);font-weight:750}
h2{font-size:clamp(21px,2.4vw,31px);letter-spacing:-.03em}
p,footer,small{font-size:14px;color:var(--dim)}
button,select{font:inherit;background:var(--key);color:inherit;border:1px solid transparent;
 border-radius:6px;min-height:44px;padding:8px 14px;cursor:pointer;touch-action:manipulation}
button:hover:not(:disabled),select:hover{border-color:var(--amber)}
button:focus-visible,select:focus-visible{outline:3px solid var(--amber);outline-offset:2px}
button:disabled{opacity:.42;cursor:default}
.summary{color:var(--ok);font-weight:650;white-space:nowrap}
progress{accent-color:var(--ok);width:clamp(72px,12vw,180px);height:12px}
#acts{display:flex;gap:8px;overflow:auto;padding:15px 3px}
#acts button{flex:1 0 auto;min-width:100px;background:var(--surface);font-weight:700}
#acts button[aria-current]{background:var(--amber);color:#191b1d}
#acts small{color:inherit;font-weight:450;margin-left:10px}
.layout{display:grid;grid-template-columns:246px minmax(0,1fr);gap:clamp(18px,3.8vw,52px)}
aside{position:relative;border-right:1px solid var(--line);padding-right:14px}
.listrow{display:grid;grid-template-columns:22px 1fr 1.4fr 1fr .8fr;text-align:right;align-items:center;
 gap:6px;width:100%;padding:8px 6px;background:none;border-radius:4px;line-height:1.2}
button.listrow{font:15px var(--mono);min-height:40px}
.listrow span:first-child{color:var(--ok)}
.listrow span:nth-child(3){font-weight:700}
.listrow[aria-current]{color:var(--amber);background:#453928}
#rows{position:absolute;inset:36px 14px 0 0;overflow:auto;overscroll-behavior:contain}
article{min-width:0}
#jump{max-width:49%;padding:6px 9px;font-size:14px}
.stats{padding:12px 0 16px;align-items:flex-end;justify-content:space-between;border-bottom:1px solid var(--line)}
.stats div{display:grid;gap:3px;font-size:14px;color:var(--dim)}
.stats strong{font:700 clamp(38px,5vw,68px)/1.12 var(--mono);color:var(--ink);letter-spacing:-.065em}
#bank,#pattern{color:var(--amber)}
#bpm.long{font-size:clamp(26px,3.4vw,50px)}
.line.mutes{margin:18px 0 4px;gap:5px;flex-wrap:wrap}
.mutes strong{font-size:18px}
#muted{color:var(--mute);font-weight:650}
#keys{display:grid;grid-template-columns:repeat(8,1fr);gap:7px;margin:12px 0}
.pad{display:grid;text-align:center;padding:6px 0 5px;background:var(--surface);border-radius:5px;
 border:1px solid var(--line);color:var(--dim);gap:2px}
.pad b{font:700 clamp(22px,2.7vw,34px)/1.15 var(--mono);color:var(--ink)}
.pad span{font-size:13px;font-weight:550}
.pad small{font:bold 12px var(--mono);color:var(--ok)}
.pad.mute{background:var(--mute);border-color:var(--mute)}
.pad.mute,.mute b,.mute small{color:#29191c}
.end{margin:10px 0 16px;font-size:15px;color:var(--dim)}
.end b{color:var(--amber)}
.end.last{color:var(--ink);font-weight:600}
.actions{gap:8px}
.actions button{min-height:52px;font-weight:650}
#advance{background:var(--amber);color:#191c20;flex:1}
#advance:disabled{background:var(--ok);opacity:1}
#undo,#reset{background:none;font-size:14px;text-decoration:underline;color:var(--dim);padding:4px}
#undo{color:var(--ok)}
#status{margin-top:5px;min-height:36px}
footer{padding-top:6px;border-top:1px solid var(--line);flex-wrap:wrap}
#cache.alert{color:var(--mute)}
@media(max-width:940px){
 .layout{grid-template-columns:1fr}aside{display:none}main{max-width:780px;width:94%}
}
@media(max-width:600px){
 body{font-size:14px}header,.line{gap:6px}.summary{gap:6px;font-size:13px}progress{width:55px}
 #acts{padding:11px 1px;gap:5px}#acts button{padding:4px 2px;min-width:82px}
 #acts small{display:block;font-size:12px;margin:0}
 .stats{gap:6px;padding:12px 0}.stats div{font-size:11px}
 .stats strong{font-size:clamp(26px,8vw,43px)}#bpm.long{font-size:5.5vw}
 .mutes strong{font-size:15px}.line.mutes{margin-top:12px}
 #keys{gap:3px;margin:10px 0}.pad{gap:4px}.pad b{font-size:21px}.pad span{font-size:10px}.pad small{font-size:10px}
 .end{font-size:13px;margin:8px 0 12px}.actions{gap:6px}.actions button{padding:6px 10px}
 .shortcut{display:none}footer{gap:6px}#cache{flex:1}footer small{order:1;width:100%;font-size:12px}
}
@media(max-width:360px){h2{font-size:17px}progress{display:none}.pad span{font-size:9px}.stats div{font-size:10px}}
</style></head>
<body><main>
<header><h1><span id="name"></span> / SONG EDIT</h1>
<div class="summary"><span id="total"></span><progress id="progress" aria-label="Готовые строки"></progress></div></header>
<nav id="acts" aria-label="Акты"></nav>
<div class="layout">
<aside><p class="listrow"><span></span><span>№</span><span>PTN</span><span>BPM</span><span>LEN</span></p>
<nav id="rows" aria-label="Строки текущего акта"></nav></aside>
<article>
<div class="line"><h2 id="line" aria-live="polite"></h2><select id="jump" aria-label="Перейти к строке"></select></div>
<div class="stats">
<div>Банк<strong id="bank"></strong></div><div>Паттерн<strong id="pattern"></strong></div>
<div>ROW BPM<strong id="bpm"></strong></div><div>LEN<strong id="length"></strong></div>
<div>ROW REPEAT<strong id="repeat"></strong></div>
</div>
<div class="line mutes"><strong>ROW MUTE → YES</strong><span id="muted"></span></div>
<p>Сверь итог на приборе. MUTE — дорожка заглушена, ON — открыта. Нажми только те кнопки TRIG, где состояние отличается.</p>
<div id="keys" role="list" aria-label="Итоговые состояния кнопок TRIG"></div>
<div class="end" id="end">После последней строки акта выбери <b>END → <span id="stop"></span></b>.</div>
<div class="actions">
<button id="prev" aria-label="Предыдущая строка">←</button><button id="advance"></button>
<button id="next" aria-label="Следующая строка без отметки">→</button>
</div>
<div id="status" class="line"><p class="shortcut">← → листать без отметки · Enter подтвердить строку</p>
<button id="undo" hidden>Снять отметку</button></div>
</article></div>
<footer><small>__CREATED__ · Codex · Источник Transfer.sha256</small>
<span id="cache"></span><button id="reset">Сбросить прогресс</button></footer>
<noscript>Для показа строк включи JavaScript в браузере.</noscript>
</main>
<script type="application/json" id="data">__SONG_DATA__</script>
<script>
"use strict";
const el = id => document.getElementById(id);
const data = JSON.parse(el("data").textContent);
const all = data.acts.flatMap(a => a.rows.map(row => ({...row,act:a.act})));
const key = "mk1.songEdit.v1." + data.digest;
const valid = n => Number.isInteger(n) && n >= 0 && n < all.length;
const pad = n => String(n).padStart(2,"0");
let cursor = 0, done = new Set(), cache = true;
el("name").textContent = data.name;
document.title = data.name + " / SONG EDIT";
el("progress").max = all.length;
function transient(){
  cache = false;
  el("cache").classList.add("alert");
  el("cache").textContent = "Прогресс доступен только до закрытия страницы.";
}
function save(){
  if(!cache) return;
  try {
    localStorage.setItem(key,JSON.stringify({cursor,done:Array.from(done)}));
    el("cache").textContent = "Прогресс сохранён в этом браузере.";
  } catch {transient()}
}
try {
  const saved = localStorage.getItem(key);
  if(saved !== null){
    const state = JSON.parse(saved);
    if(!valid(state.cursor) || !Array.isArray(state.done) || !state.done.every(valid)) throw Error();
    cursor = state.cursor;
    done = new Set(state.done);
  }
  save();
} catch {transient()}
function go(index){
  if(!valid(index)) return;
  cursor = index;
  save();
  render();
}
function render(){
  const row = all[cursor], act = data.acts[row.act-1], last = row.row === act.rows.length;
  el("total").textContent = done.size + " из " + all.length;
  el("progress").value = done.size;
  el("line").textContent = "Строка " + pad(row.row) + " / " + act.rows.length;
  for(const field of ["bank","pattern","bpm","length","repeat"]) el(field).textContent = row[field];
  el("bpm").classList.toggle("long",String(row.bpm).length > 4);
  el("stop").textContent = act.end;
  el("end").classList.toggle("last",last);
  el("muted").textContent = row.muted_trigs.length ? "MUTE · " + row.muted_trigs.join(" ") : "Все дорожки открыты";
  el("keys").replaceChildren();
  for(let n=1;n<=16;n++){
    const muted = row.muted_trigs.includes(n), node = document.createElement("div");
    node.className = "pad" + (muted ? " mute" : "");
    node.setAttribute("role","listitem");
    const label = n <= 8 ? "T"+n : "MIDI " + "ABCDEFGH"[n-9];
    node.innerHTML = "<span>"+label+"</span><b>"+n+"</b><small>"+(muted?"MUTE":"ON")+"</small>";
    el("keys").append(node);
  }
  el("acts").replaceChildren();
  let start=0;
  for(const a of data.acts){
    const first = start, indices = a.rows.map((_,i) => first+i), button = document.createElement("button");
    button.innerHTML = "Акт " + a.act + "<small>" + indices.filter(i=>done.has(i)).length + " / " + indices.length + "</small>";
    if(a.act===row.act) button.setAttribute("aria-current","true");
    button.onclick = () => go(indices.find(i=>!done.has(i)) ?? first);
    el("acts").append(button);
    start += indices.length;
  }
  const jump = el("jump"), list = el("rows"), first = cursor-row.row+1;
  jump.replaceChildren(); list.replaceChildren();
  act.rows.forEach((r,offset) => {
    const index = first+offset, mark = done.has(index)?"✓":"", button = document.createElement("button");
    jump.add(new Option(mark+" "+pad(r.row)+"  /  "+r.pattern+"  /  "+r.bpm+" BPM",String(index)));
    button.className = "listrow";
    for(const text of [mark,pad(r.row),r.pattern,r.bpm,r.length]){
      const cell = document.createElement("span");
      cell.textContent = text; button.append(cell);
    }
    if(index===cursor) button.setAttribute("aria-current","step");
    button.onclick = () => go(index);
    list.append(button);
  });
  jump.value = String(cursor);
  const selected = list.children[row.row-1];
  if(selected.offsetTop < list.scrollTop || selected.offsetTop+selected.offsetHeight > list.scrollTop+list.clientHeight){
    list.scrollTop = selected.offsetTop-list.clientHeight/2;
  }
  el("prev").disabled = cursor===0;
  el("next").disabled = cursor===all.length-1;
  el("undo").hidden = !done.has(cursor);
  el("advance").disabled = done.size===all.length;
  el("advance").textContent = done.size===all.length ? "Все строки отмечены" :
    done.has(cursor) ? "К следующей неотмеченной" : last ? "Строка и STOP готовы" : "Строка готова";
}
function advance(){
  if(done.size===all.length) return;
  done.add(cursor);
  let i=cursor;
  while(done.size<all.length && done.has(i)) i=(i+1)%all.length;
  go(i);
}
el("jump").onchange = e => {go(Number(e.target.value)); e.target.blur()};
el("prev").onclick = e => {go(cursor-1); e.currentTarget.blur()};
el("next").onclick = e => {go(cursor+1); e.currentTarget.blur()};
el("advance").onclick = advance;
el("undo").onclick = () => {done.delete(cursor); go(cursor)};
el("reset").onclick = () => {
  el("reset").blur();
  if(!confirm("Сбросить отметки всех актов и вернуться к первой строке?")) return;
  done.clear(); cache = true; el("cache").classList.remove("alert"); go(0);
};
document.addEventListener("keydown",e=>{
  if(e.ctrlKey || e.metaKey || e.altKey || e.target.tagName==="SELECT") return;
  if(e.key==="ArrowLeft" || e.key==="ArrowRight"){
    e.preventDefault(); go(cursor+(e.key==="ArrowLeft"?-1:1));
  } else if(e.key==="Enter" && (e.target.tagName!=="BUTTON" || e.target===el("advance"))){
    e.preventDefault(); if(!e.repeat) advance();
  }
});
render();
</script></body></html>"""


if __name__ == "__main__":
    main()
