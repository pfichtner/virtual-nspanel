"""Branded replacement page for the upstream nextion-tools Viewer (:8080).

Option A (see run_emulator.py): run_emulator assigns this string to
``nextion_tools.emu.viewer.PAGE`` before constructing ``Viewer``, whose
nested handler resolves ``PAGE`` from module globals at request time.
Endpoints are byte-for-byte the upstream ones (``/``, ``/frame.png``,
``/state``, ``POST /touch``) -- only the presentation changes: dark-bezel
hardware stage (with the two hardware buttons below the display, which
publish their level to the dashboard's ``/api/hw-button``), status pills,
demoted diagnostics, touch feedback, and
log tools. Pure inline HTML/CSS/vanilla JS: no framework, no CDN, no
webfont, no build step.

``__DASHBOARD_URL__`` is substituted by run_emulator.py (--dashboard-url):
"auto" (same host, port 8090, derived in JS), a URL, or "" to hide the link.
"""

VIEWER_PAGE = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Virtual NSPanel — Display</title>
<link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 24 24'%3E%3Crect x='2' y='5' width='20' height='14' rx='2' fill='%23111'/%3E%3Crect x='4' y='7' width='16' height='10' fill='%230b6bcb'/%3E%3C/svg%3E">
<style>
:root{
  --bg:#f4f4f1; --fg:#1d1d1b; --muted:#5c5c56; --panel:#ffffff; --line:#dbdad3;
  --accent:#0b6bcb; --ok:#177245; --warn:#8a5d00; --warn-bg:#fdf3d7;
  --bad:#b3261e; --bad-bg:#fdecea; --bezel:#0b0b0b;
  --code-bg:#151513; --code-fg:#dcdcd2;
  --shadow:0 10px 30px rgba(25,25,18,.20),0 2px 8px rgba(25,25,18,.14);
  --shadow-sm:0 1px 3px rgba(25,25,18,.10);
}
@media (prefers-color-scheme: dark){
  :root:not([data-theme="light"]){
    --bg:#141413; --fg:#ececea; --muted:#a8a8a0; --panel:#20201e; --line:#373731;
    --accent:#6aa9f0; --ok:#62cc8d; --warn:#e6b94d; --warn-bg:#2e2610;
    --bad:#f2938c; --bad-bg:#331b18; --bezel:#050505;
    --code-bg:#0c0c0b; --code-fg:#d8d8cc;
    --shadow:0 10px 30px rgba(0,0,0,.55),0 2px 8px rgba(0,0,0,.4);
    --shadow-sm:0 1px 3px rgba(0,0,0,.5);
  }
}
:root[data-theme="dark"]{
  --bg:#141413; --fg:#ececea; --muted:#a8a8a0; --panel:#20201e; --line:#373731;
  --accent:#6aa9f0; --ok:#62cc8d; --warn:#e6b94d; --warn-bg:#2e2610;
  --bad:#f2938c; --bad-bg:#331b18; --bezel:#050505;
  --code-bg:#0c0c0b; --code-fg:#d8d8cc;
  --shadow:0 10px 30px rgba(0,0,0,.55),0 2px 8px rgba(0,0,0,.4);
  --shadow-sm:0 1px 3px rgba(0,0,0,.5);
}
*{box-sizing:border-box}
html{scrollbar-color:var(--line) transparent}
body{margin:0;background:var(--bg);color:var(--fg);font:14px/1.45 system-ui,-apple-system,"Segoe UI",sans-serif}
button{font:inherit}
:focus-visible{outline:2px solid var(--accent);outline-offset:2px}
svg.ic{width:17px;height:17px;flex:none}
svg[hidden]{display:none!important}
[hidden]{display:none!important}
/* header */
.topbar{position:sticky;top:0;z-index:10;display:flex;flex-wrap:wrap;align-items:center;gap:10px 14px;
  padding:10px 18px;border-bottom:1px solid var(--line);
  background:color-mix(in srgb,var(--bg) 90%,transparent);backdrop-filter:blur(8px)}
.brand{display:flex;align-items:center;gap:10px;min-width:0}
.logo{display:grid;place-items:center;width:36px;height:36px;border:1px solid var(--line);
  border-radius:10px;background:var(--panel);color:var(--accent)}
.logo svg{width:21px;height:21px}
.brand h1{font-size:17px;margin:0;line-height:1.15;white-space:nowrap}
.brand .sub{font-size:12px;color:var(--muted);white-space:nowrap}
.spacer{flex:1}
.pill{display:inline-flex;align-items:center;gap:7px;border:1px solid var(--line);background:var(--panel);
  border-radius:999px;padding:4px 12px;font-size:12px;font-weight:600;color:var(--muted);text-decoration:none}
.pill .dot{width:8px;height:8px;border-radius:50%;background:var(--muted);flex:none}
.pill.ok{color:var(--ok);border-color:color-mix(in srgb,var(--ok) 45%,var(--line))}
.pill.ok .dot{background:var(--ok);animation:pulse 2.4s infinite}
.pill.bad{color:var(--bad);border-color:color-mix(in srgb,var(--bad) 45%,var(--line));background:var(--bad-bg)}
.pill.bad .dot{background:var(--bad)}
.pill.warn{color:var(--warn);border-color:color-mix(in srgb,var(--warn) 50%,var(--line));background:var(--warn-bg)}
.pill.warn .dot{background:var(--warn)}
@keyframes pulse{0%,100%{opacity:1}50%{opacity:.45}}
.icon-btn{display:inline-grid;place-items:center;width:34px;height:34px;border-radius:9px;
  border:1px solid var(--line);background:var(--panel);color:var(--fg);cursor:pointer;text-decoration:none}
.icon-btn:hover{border-color:var(--accent);color:var(--accent)}
.icon-btn[aria-pressed="true"]{background:var(--accent);border-color:var(--accent);color:#fff}
/* layout */
main{display:grid;grid-template-columns:minmax(0,1fr) 344px;gap:16px;align-items:start;
  max-width:1460px;margin:0 auto;padding:16px 18px}
@media (max-width:920px){main{grid-template-columns:minmax(0,1fr)}}
.card{background:var(--panel);border:1px solid var(--line);border-radius:14px;
  box-shadow:var(--shadow-sm);padding:14px}
aside{display:grid;gap:16px;min-width:0}
.card h2{font-size:11px;letter-spacing:.14em;text-transform:uppercase;color:var(--muted);margin:0 0 10px;font-weight:700}
/* stage + bezel */
#stage-card{overflow:hidden}
#stage-card:fullscreen{display:flex;flex-direction:column;background:var(--bg);border:0;border-radius:0;overflow:auto}
.bezel{background:var(--bezel);border-radius:18px;padding:12px 14px 12px;
  box-shadow:inset 0 1px 0 rgba(255,255,255,.09),var(--shadow)}
.bezel-top{display:flex;justify-content:space-between;align-items:center;color:#8f8f88;
  font-size:10px;font-weight:700;letter-spacing:.22em;text-transform:uppercase;padding:0 4px 9px}
.led{width:8px;height:8px;border-radius:50%;background:#34d399;box-shadow:0 0 8px #34d399}
body.stale .led{background:#f87171;box-shadow:0 0 8px #f87171}
/* hardware buttons below the display */
.hw-buttons{display:flex;justify-content:space-between;align-items:center;padding:10px 4px 2px;gap:12px}
.hw-btn{display:inline-flex;align-items:center;gap:8px;border:1px solid #2c2c2c;border-radius:999px;
  background:linear-gradient(#262626,#171717);color:#cfcfc8;padding:8px 18px;font-size:11px;font-weight:700;
  letter-spacing:.18em;text-transform:uppercase;cursor:pointer;touch-action:none;user-select:none;-webkit-user-select:none;
  box-shadow:inset 0 1px 0 rgba(255,255,255,.12),0 2px 6px rgba(0,0,0,.45)}
.hw-btn:hover{border-color:#4a4a4a;color:#fff}
.hw-btn[aria-pressed="true"]{background:var(--accent);border-color:var(--accent);color:#fff;transform:translateY(1px);
  box-shadow:inset 0 2px 6px rgba(0,0,0,.35)}
.hw-btn:disabled{opacity:.45;cursor:not-allowed}
.hw-hint{color:#8f8f88;font-size:10px;font-weight:700;letter-spacing:.22em;text-transform:uppercase}
@media (max-width:480px){.hw-hint{display:none}}
.stage-sizer{margin:0 auto;transition:width .18s ease}
#stage-card[data-zoom="fit"] .stage-sizer{width:min(100%,1008px)}
#stage-card[data-zoom="100"] .stage-sizer{width:508px}
#stage-card[data-zoom="150"] .stage-sizer{width:748px}
#stage-card:fullscreen[data-zoom="fit"] .stage-sizer{width:min(1208px,94vw,calc((100vh - 170px)*1.5))}
#stage-card:fullscreen[data-zoom="100"] .stage-sizer{width:min(508px,94vw)}
#stage-card:fullscreen[data-zoom="150"] .stage-sizer{width:min(1812px,141vw,calc((100vh - 170px)*2.25))}
.screen-wrap{position:relative;width:100%;background:#000;border-radius:8px;overflow:hidden;aspect-ratio:3/2}
#stage-card:fullscreen .bezel{margin:auto;width:100%}
.stage-scroll{overflow-x:auto;padding-bottom:14px}
#frame{position:absolute;inset:0;display:block;width:100%;height:100%;background:#000;image-rendering:pixelated;
  touch-action:none;cursor:pointer;user-select:none;-webkit-user-drag:none}
#frame:active{cursor:grabbing}
body.stale #frame{opacity:.35;filter:grayscale(.65)}
#touch-dot{position:absolute;width:26px;height:26px;margin:-13px 0 0 -13px;border-radius:50%;
  border:2px solid #fff;background:color-mix(in srgb,var(--accent) 65%,transparent);
  opacity:0;transform:scale(.55);pointer-events:none;transition:opacity .12s,transform .12s}
#touch-dot.show{opacity:1;transform:scale(1)}
#touch-dot::after{content:"";position:absolute;inset:-2px;border-radius:50%;border:2px solid #fff;opacity:0}
#touch-dot.show::after{animation:ripple .45s ease-out}
@keyframes ripple{from{transform:scale(.6);opacity:.9}to{transform:scale(2.1);opacity:0}}
#boot{position:absolute;inset:0;background:#050505;color:#cfcfc8;display:grid;place-items:center;text-align:center}
#boot.done{display:none}
#boot .spinner{width:26px;height:26px;margin:0 auto 10px;border-radius:50%;
  border:3px solid #333;border-top-color:var(--accent);animation:spin .9s linear infinite}
#boot p{margin:0;font-size:13px}
#boot small{color:#8f8f88}
@keyframes spin{to{transform:rotate(360deg)}}
#stalechip{position:absolute;top:10px;left:50%;transform:translateX(-50%);white-space:nowrap;
  background:var(--bad-bg);color:var(--bad);border:1px solid var(--bad);border-radius:999px;
  padding:4px 12px;font-size:12px;font-weight:700}
#stalechip[hidden]{display:none}
.caption{display:flex;flex-wrap:wrap;justify-content:space-between;gap:4px 14px;
  padding-top:10px;font-size:12px;color:var(--muted)}
.caption .mono{font-family:ui-monospace,SFMono-Regular,Menlo,monospace;font-variant-numeric:tabular-nums}
.toolbar{display:flex;flex-wrap:wrap;align-items:center;gap:8px;margin-top:12px;padding-top:12px;border-top:1px solid var(--line)}
.seg{display:inline-flex;border:1px solid var(--line);border-radius:999px;overflow:hidden}
.seg button{border:0;background:transparent;color:var(--muted);padding:5px 13px;font-size:12px;font-weight:650;cursor:pointer}
.seg button[aria-pressed="true"]{background:var(--accent);color:#fff}
.btn{display:inline-flex;align-items:center;gap:6px;border:1px solid var(--line);background:var(--panel);
  color:var(--fg);border-radius:999px;padding:6px 14px;font-size:12px;font-weight:650;cursor:pointer;text-decoration:none}
.btn:hover{border-color:var(--accent);color:var(--accent)}
.btn[aria-pressed="true"]{background:var(--accent);border-color:var(--accent);color:#fff}
.btn.primary{background:var(--accent);border-color:var(--accent);color:#fff}
/* aside cards */
.big-page{font-size:26px;font-weight:650;line-height:1.1;margin:1px 0 2px;word-break:break-word}
.big-page small{font-size:12px;color:var(--muted);font-weight:500}
dl.kv{display:grid;grid-template-columns:118px 1fr;gap:5px 12px;margin:8px 0 0;font-size:13px}
dl.kv dt{color:var(--muted)}
dl.kv dd{margin:0;font-variant-numeric:tabular-nums;word-break:break-word}
dd.bad,.bad{color:var(--bad)}
meter{width:100%;accent-color:var(--accent)}
details.card{padding:0;overflow:hidden}
details.card>summary{display:flex;align-items:center;gap:8px;padding:13px 14px;cursor:pointer;
  font-size:11px;letter-spacing:.14em;text-transform:uppercase;font-weight:700;color:var(--muted);list-style:none}
details.card>summary::-webkit-details-marker{display:none}
details.card>summary .chev{transition:transform .15s;margin-left:auto}
details[open]>summary .chev{transform:rotate(90deg)}
.diag-body{padding:0 14px 14px}
.badge{display:inline-flex;align-items:center;border-radius:999px;padding:1px 9px;font-size:11px;
  font-weight:700;letter-spacing:0;text-transform:none;border:1px solid transparent}
.badge.warn{background:var(--warn-bg);color:var(--warn);border-color:color-mix(in srgb,var(--warn) 50%,var(--line))}
.badge.bad{background:var(--bad-bg);color:var(--bad);border-color:color-mix(in srgb,var(--bad) 45%,var(--line))}
.badge[hidden]{display:none}
pre.log{margin:8px 0 0;background:var(--code-bg);color:var(--code-fg);border-radius:10px;padding:10px 12px;
  font:11.5px/1.55 ui-monospace,SFMono-Regular,Menlo,monospace;white-space:pre-wrap;word-break:break-all;
  max-height:38vh;min-height:120px;overflow:auto}
pre.log.rejected{color:#f09a92}
pre.log.flash{animation:flash .6s ease-out}
@keyframes flash{from{background:color-mix(in srgb,var(--accent) 35%,var(--code-bg))}to{background:var(--code-bg)}}
.cmd-tools{display:flex;gap:6px;align-items:center;margin-bottom:2px}
.cmd-tools input{flex:1;min-width:0;background:var(--panel);border:1px solid var(--line);border-radius:9px;
  padding:7px 10px;color:var(--fg);font-size:12px}
.mini-btn{width:31px;height:31px}
.cmd-tools .btn{padding:5px 11px}
footer{display:flex;flex-wrap:wrap;gap:6px 18px;justify-content:space-between;
  max-width:1460px;margin:0 auto;padding:0 18px 18px;font-size:12px;color:var(--muted)}
kbd{background:var(--panel);border:1px solid var(--line);border-bottom-width:2px;border-radius:5px;
  padding:0 5px;font:11px ui-monospace,monospace;color:var(--fg)}
@media (prefers-reduced-motion: reduce){
  .pill.ok .dot,#boot .spinner,#touch-dot.show::after,pre.log.flash{animation:none}
  .stage-sizer,#touch-dot,details.card>summary .chev{transition:none}
}
</style>
</head>
<body>
<header class="topbar">
  <div class="brand">
    <span class="logo" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round"><rect x="2.5" y="4.5" width="19" height="13" rx="2"/><rect x="5" y="7" width="14" height="8" rx="1"/><path d="M9 21h6M12 17.5V21"/></svg></span>
    <div><h1>Virtual NSPanel</h1><div class="sub" id="subpage">live display</div></div>
  </div>
  <span class="spacer"></span>
  <span class="pill ok" id="pill-conn"><span class="dot"></span><span id="conn-text">connecting…</span></span>
  <span class="pill" id="pill-page">page&nbsp;<strong id="page-pill-text">–</strong></span>
  <a class="pill warn" href="#diagnostics" id="pill-err" hidden><span class="dot"></span><span id="err-pill-text">0 unsupported</span></a>
  <button class="icon-btn" id="btn-theme" title="Toggle theme (t)" aria-label="Toggle theme">
    <svg class="ic" id="ico-moon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12.8A9 9 0 1 1 11.2 3a7 7 0 0 0 9.8 9.8Z"/></svg>
    <svg class="ic" id="ico-sun" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" hidden><circle cx="12" cy="12" r="4"/><path d="M12 2v2M12 20v2M4.9 4.9l1.4 1.4M17.7 17.7l1.4 1.4M2 12h2M20 12h2M4.9 19.1l1.4-1.4M17.7 6.3l1.4-1.4"/></svg>
  </button>
  <button class="icon-btn" id="btn-fs" title="Fullscreen (f)" aria-label="Fullscreen">
    <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M8 3H5a2 2 0 0 0-2 2v3M16 3h3a2 2 0 0 1 2 2v3M8 21H5a2 2 0 0 1-2-2v-3M16 21h3a2 2 0 0 0 2-2v-3"/></svg>
  </button>
  <a class="icon-btn" id="dash-link" href="#" title="Open management dashboard" aria-label="Open management dashboard" target="_blank" rel="noopener">
    <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 3h6v6M10 14 21 3M21 14v5a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h5"/></svg>
  </a>
</header>
<main>
  <section class="card" id="stage-card" data-zoom="fit" aria-label="Virtual display">
    <div class="stage-scroll">
     <div class="stage-sizer">
      <div class="bezel">
        <div class="bezel-top"><span>Virtual NSPanel</span><span class="led" aria-hidden="true"></span></div>
        <div class="screen-wrap" id="screen-wrap">
          <img id="frame" alt="Virtual NSPanel display" draggable="false">
          <div id="touch-dot" aria-hidden="true"></div>
          <div id="boot"><div><div class="spinner"></div><p>Waiting for display…</p><small>first frame takes a moment after boot</small></div></div>
          <div id="stalechip" hidden>Viewer unreachable — reconnecting…</div>
        </div>
        <div class="hw-buttons" role="group" aria-label="Hardware buttons below the display">
          <button type="button" class="hw-btn" id="hw-left" data-hw-button="left" aria-pressed="false"
                  aria-label="Left hardware button" title="Hold to press (z)">Left <kbd>z</kbd></button>
          <span class="hw-hint" aria-hidden="true">hold to press</span>
          <button type="button" class="hw-btn" id="hw-right" data-hw-button="right" aria-pressed="false"
                  aria-label="Right hardware button" title="Hold to press (x)">Right <kbd>x</kbd></button>
        </div>
       </div>
     </div>
    </div>
    <div class="caption">
      <span id="touch-coords">click / drag = touch</span>
      <span class="mono" id="meta">–</span>
    </div>
    <div class="toolbar">
      <div class="seg" role="group" aria-label="Display zoom">
        <button type="button" data-zoom-val="fit" aria-pressed="true">Fit</button>
        <button type="button" data-zoom-val="100" aria-pressed="false">100%</button>
        <button type="button" data-zoom-val="150" aria-pressed="false">150%</button>
      </div>
      <span class="spacer"></span>
      <button type="button" class="btn" id="btn-pause" aria-pressed="false" title="Pause live updates (p)">
        <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M9 5v14M15 5v14"/></svg>
        <span id="pause-label">Pause live</span>
      </button>
      <a class="btn" href="/frame.png" download="nspanel-frame.png" title="Download current frame as PNG">
        <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4M7 10l5 5 5-5M12 15V3"/></svg>
        Frame
      </a>
    </div>
  </section>
  <aside aria-label="Display status and diagnostics">
    <section class="card" aria-label="Live status">
      <h2>Live</h2>
      <div class="big-page"><span id="page-big">–</span> <small id="page-id"></small></div>
      <dl class="kv">
        <dt>Connection</dt><dd id="conn-val">–</dd>
        <dt>Touch</dt><dd id="touch-val">idle</dd>
        <dt>Asleep</dt><dd id="asleep-val">–</dd>
        <dt>Last update</dt><dd id="lastseen-val">–</dd>
        <dt id="terminal-label" hidden>Terminal</dt><dd id="terminal" hidden>–</dd>
      </dl>
    </section>
    <details class="card" id="diagnostics">
      <summary>Diagnostics <span class="badge warn" id="diag-badge" hidden>0</span>
        <svg class="ic chev" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m9 6 6 6-6 6"/></svg>
      </summary>
      <div class="diag-body">
        <dl class="kv">
          <dt>MCU</dt><dd id="connected">–</dd>
          <dt>Return codes</dt><dd id="bkcmd" title="bkcmd — whether the display sends return codes for executed commands">–</dd>
          <dt>Instructions</dt><dd id="count">0</dd>
          <dt>Rejected (1a)</dt><dd id="errors">0</dd>
          <dt>Input buffer</dt><dd id="buffer">flow model off</dd>
          <dt>Overflows</dt><dd id="overflows">0</dd>
        </dl>
        <meter id="level" min="0" max="1" value="0" hidden></meter>
        <h2 style="margin-top:14px">Last rejected</h2>
        <pre class="log rejected" id="rejected"></pre>
      </div>
    </details>
    <section class="card" aria-label="Display commands">
      <h2>Last instructions</h2>
      <div class="cmd-tools">
        <input type="search" id="cmd-filter" placeholder="Filter commands…" aria-label="Filter commands">
        <button type="button" class="btn" id="btn-freeze" aria-pressed="false" title="Freeze log updates while reading">Freeze</button>
        <button type="button" class="icon-btn mini-btn" id="btn-copy" title="Copy commands" aria-label="Copy commands">
          <svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="12" height="12" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1" transform="translate(1 1)"/></svg>
        </button>
      </div>
      <pre class="log" id="commands"></pre>
    </section>
  </aside>
</main>
<footer>
  <span><kbd>f</kbd> fullscreen · <kbd>d</kbd> diagnostics · <kbd>t</kbd> theme · <kbd>p</kbd> pause live · <kbd>z</kbd>/<kbd>x</kbd> hold left/right hardware buttons</span>
  <span id="foot-note">Virtual NSPanel viewer · click the screen to touch the panel</span>
</footer>
<script>
const $=id=>document.getElementById(id);
const frame=$("frame"),screenWrap=$("screen-wrap"),stage=$("stage-card"),dot=$("touch-dot"),
  boot=$("boot"),stalechip=$("stalechip"),coords=$("touch-coords"),meta=$("meta"),
  pillConn=$("pill-conn"),connText=$("conn-text"),diag=$("diagnostics");

/* theme: auto (system) by default, toggle persists explicit choice */
const root=document.documentElement,mq=window.matchMedia("(prefers-color-scheme: dark)");
const icoSun=$("ico-sun"),icoMoon=$("ico-moon");
function storedTheme(){try{return localStorage.getItem("vns-theme")}catch(e){return null}}
function effTheme(){return storedTheme()||(mq.matches?"dark":"light")}
function paintTheme(){const d=effTheme()==="dark";icoSun.toggleAttribute("hidden",!d);icoMoon.toggleAttribute("hidden",d)}
function toggleTheme(){
  const n=effTheme()==="dark"?"light":"dark";
  try{localStorage.setItem("vns-theme",n)}catch(e){}
  root.dataset.theme=n;paintTheme();
}
$("btn-theme").onclick=toggleTheme;
if(mq.addEventListener)mq.addEventListener("change",paintTheme);
if(storedTheme())root.dataset.theme=storedTheme();
paintTheme();

/* dashboard link: "auto" = same host :8090 (run_emulator --dashboard-url) */
const DASH_URL="__DASHBOARD_URL__",dashLink=$("dash-link");
if(DASH_URL==="")dashLink.style.display="none";
else dashLink.href=DASH_URL==="auto"?location.protocol+"//"+location.hostname+":8090/":DASH_URL;

/* hardware buttons below the display publish their level to the
   dashboard (the Viewer handler has no custom endpoints; the dashboard
   owns the MQTT broker connection and replies with CORS headers).
   No dashboard URL configured -> buttons disabled, honestly. */
const HW_ENDPOINT=DASH_URL===""?null:
  (DASH_URL==="auto"?location.protocol+"//"+location.hostname+":8090/api/hw-button"
                    :DASH_URL.replace(/\/+$/,"")+"/api/hw-button");
const HWBTNS={left:$("hw-left"),right:$("hw-right")};
if(!HW_ENDPOINT)for(const s of["left","right"]){const e2=HWBTNS[s];if(e2){e2.disabled=true;e2.title="Hardware buttons need the dashboard (see --dashboard-url)"}}
let hwHeld={left:false,right:false},hwChain=Promise.resolve();
function hwButton(side,pressed){
  if(!HW_ENDPOINT||hwHeld[side]===pressed)return hwChain;
  hwHeld[side]=pressed;
  const el=HWBTNS[side];if(el)el.setAttribute("aria-pressed",String(pressed));
  coords.textContent="button "+side+(pressed?" press":" release");
  hwChain=hwChain.then(async()=>{
    const r=await fetch(HW_ENDPOINT,{method:"POST",headers:{"Content-Type":"application/json"},
      body:JSON.stringify({button:side,pressed})}).catch(()=>null);
    if(!r||!r.ok){hwHeld[side]=false;const e2=HWBTNS[side];if(e2)e2.setAttribute("aria-pressed","false");}
  }).catch(()=>{});
  return hwChain;
}
for(const side of["left","right"]){
  const el=HWBTNS[side];if(!el)continue;
  el.addEventListener("pointerdown",e=>{
    if(e.pointerType==="mouse"&&e.button!==0)return;
    try{el.setPointerCapture(e.pointerId)}catch(err){}
    hwButton(side,true);e.preventDefault();
  });
  const rel=()=>{if(hwHeld[side])hwButton(side,false)};
  el.addEventListener("pointerup",rel);
  el.addEventListener("pointercancel",rel);
  el.addEventListener("lostpointercapture",rel);
  el.addEventListener("contextmenu",e=>e.preventDefault());
  el.addEventListener("click",e=>{if(e.detail===0){hwButton(side,true);setTimeout(()=>hwButton(side,false),150)}});
}
window.addEventListener("blur",()=>{hwButton("left",false);hwButton("right",false)});

/* fullscreen + zoom */
function toggleFs(){
  if(document.fullscreenElement)document.exitFullscreen().catch(()=>{});
  else if(stage.requestFullscreen)stage.requestFullscreen().catch(()=>{});
}
$("btn-fs").onclick=toggleFs;
document.querySelectorAll("[data-zoom-val]").forEach(b=>{b.onclick=()=>{
  stage.dataset.zoom=b.dataset.zoomVal;
  document.querySelectorAll("[data-zoom-val]").forEach(x=>x.setAttribute("aria-pressed",String(x===b)));
}});

/* pause live polling */
let paused=false;
function togglePause(){
  paused=!paused;
  $("btn-pause").setAttribute("aria-pressed",String(paused));
  $("pause-label").textContent=paused?"Resume live":"Pause live";
}
$("btn-pause").onclick=togglePause;

/* command log: filter / freeze / copy */
let frozen=false,lastLines=[],lastTop="";
const cmdPre=$("commands"),cmdFilter=$("cmd-filter");
function renderCommands(lines){
  const q=cmdFilter.value.trim().toLowerCase();
  const shown=q?lines.filter(l=>l.toLowerCase().includes(q)):lines;
  cmdPre.textContent=shown.join("\n")||(q?"no commands match the filter":"");
}
$("btn-freeze").onclick=()=>{
  frozen=!frozen;
  const b=$("btn-freeze");b.setAttribute("aria-pressed",String(frozen));b.textContent=frozen?"Frozen":"Freeze";
  if(!frozen)renderCommands(lastLines);
};
cmdFilter.oninput=()=>{if(!frozen)renderCommands(lastLines)};
$("btn-copy").onclick=async()=>{
  const b=$("btn-copy"),old=b.title,text=cmdPre.textContent;
  try{await navigator.clipboard.writeText(text)}
  catch(e){
    const ta=document.createElement("textarea");ta.value=text;document.body.appendChild(ta);
    ta.select();try{document.execCommand("copy")}catch(_){}ta.remove();
  }
  b.title="Copied!";setTimeout(()=>{b.title=old},1200);
};
$("pill-err").addEventListener("click",()=>{diag.open=true});

/* touch: pointer -> /touch (upstream mapping), plus visible dot feedback.
   Posts are serialized on touchChain: un-awaited parallel fetches race on
   separate connections, so a quick tap's "up" can be handled before its
   "down" (touch_up with nothing held is a no-op and the late "down" then
   sticks) -- the click appears to need a longer hold to register. Chaining
   each POST after the previous one keeps down/move/up in order. */
let down=false,lastMove=0,size=null,dotTimer=null,touchChain=Promise.resolve();
function post(kind,e){
  if(!size)return touchChain;
  const r=frame.getBoundingClientRect();
  const x=Math.floor((e.clientX-r.left)*size[0]/r.width);
  const y=Math.floor((e.clientY-r.top)*size[1]/r.height);
  coords.textContent="touch x="+x+" y="+y;
  touchChain=touchChain.then(()=>fetch("/touch",{method:"POST",headers:{"Content-Type":"application/json"},
                         body:JSON.stringify({kind,x,y})})).catch(()=>{});
  return touchChain;
}
function showDot(e){
  const r=screenWrap.getBoundingClientRect();
  dot.style.left=((e.clientX-r.left)/r.width*100)+"%";
  dot.style.top=((e.clientY-r.top)/r.height*100)+"%";
  dot.classList.add("show");
}
frame.addEventListener("pointerdown",e=>{down=true;try{frame.setPointerCapture(e.pointerId)}catch(err){/* synthetic/inactive pointer: still post the touch */}showDot(e);post("down",e);e.preventDefault()});
frame.addEventListener("pointermove",e=>{
  if(!down)return;showDot(e);
  const now=performance.now();if(now-lastMove<30)return;lastMove=now;post("move",e);
});
function lift(e){
  if(!down)return;down=false;
  dotTimer=setTimeout(()=>dot.classList.remove("show"),320);
  post("up",e);
}
frame.addEventListener("pointerup",lift);
frame.addEventListener("pointercancel",lift);
frame.addEventListener("lostpointercapture",lift);

/* state poll (upstream logic) + status pills/cards */
let shown=-1,swapped=-1,lastOk=0,lastOkStr="";
function ago(){
  if(!lastOk)return "–";
  const s=Math.round((Date.now()-lastOk)/1000);
  return s<2?"just now":s+"s ago";
}
setInterval(()=>{$("lastseen-val").textContent=lastOk?(lastOkStr+" ("+ago()+")"):"–"},500);
async function poll(){
  if(!paused){
    try{
      const s=await (await fetch("/state")).json();
      lastOk=Date.now();lastOkStr=new Date().toLocaleTimeString();
      document.body.classList.remove("stale");stalechip.hidden=true;
      const conn=s.connected?"Connected":"Not connected";
      pillConn.className="pill "+(s.connected?"ok":"bad");connText.textContent=conn;
      $("connected").textContent=conn;$("conn-val").textContent=conn;
      const pageName=s.page===null?"–":s.page;
      $("page-big").textContent=pageName;
      $("page-id").textContent=s.page_id!=null?("(id "+s.page_id+")"):"";
      $("page-pill-text").textContent=pageName;
      $("subpage").textContent=s.page===null?"live display":("page "+pageName+(s.asleep?" · asleep":""));
      frame.alt="Virtual NSPanel display"+(s.page?", page "+s.page:"");
      $("asleep-val").textContent=s.asleep?"yes":"no";
      $("touch-val").textContent=s.touching?"touching…":"idle";
      const t=s.terminal,tl=$("terminal");
      tl.hidden=$("terminal-label").hidden=!t;
      if(t){
        tl.textContent=t.profile+": "+(t.active?"session "+t.session.toString(16)+", "+t.rectangles+" rectangles, "+
          Math.round(t.bytes/1024)+" KB":t.stopped?"ended ("+t.stopped+")":"not started")+
          (t.faults?", "+t.faults+" faults ("+t.last_fault+")":"");
        tl.className=t.faults?"bad":"";
      }
      $("bkcmd").textContent=s.bkcmd;
      $("count").textContent=s.command_count;
      const errs=$("errors");
      errs.textContent=s.error_count;errs.className=s.error_count?"bad":"";
      $("pill-err").hidden=!s.error_count;
      $("err-pill-text").textContent=s.error_count+" unsupported";
      const badge=$("diag-badge");
      badge.hidden=!s.error_count;badge.textContent=s.error_count>99?"99+":s.error_count;
      const level=$("level");
      if(s.flow_model){
        $("buffer").textContent=s.buffered+" / "+s.capacity+" B (max "+s.max_buffered+")";
        level.hidden=false;level.value=s.buffered/s.capacity;
      }else{$("buffer").textContent="flow model off";level.hidden=true}
      const ov=$("overflows");
      ov.textContent=s.overflows+(s.lost?" ("+s.lost+" lost)":"");ov.className=s.overflows?"bad":"";
      lastLines=s.commands.slice().reverse();
      if(!frozen){
        if(lastTop&&lastLines[0]!==lastTop){cmdPre.classList.remove("flash");void cmdPre.offsetWidth;cmdPre.classList.add("flash")}
        lastTop=lastLines[0]||"";
        renderCommands(lastLines);
      }
      $("rejected").textContent=s.errors.slice().reverse().map(e=>e[0]).join("\n");
      if(s.version!==shown&&(s.page!==null||(s.terminal&&s.terminal.showing))){
        const v=s.version;shown=v;
        const next=new Image();
        next.onload=()=>{
          if(v>=swapped&&next.src.endsWith("v="+v)){
            swapped=v;frame.src=next.src;size=[next.naturalWidth,next.naturalHeight];
            screenWrap.style.aspectRatio=size[1]>size[0]?"2/3":"3/2";
            boot.classList.add("done");
            meta.textContent=size[0]+"×"+size[1]+" · frame v"+v;
          }
        };
        next.src="/frame.png?v="+v;
      }
    }catch(err){
      document.body.classList.add("stale");stalechip.hidden=false;
      pillConn.className="pill bad";connText.textContent="Unreachable";
      $("conn-val").textContent="viewer unreachable";
    }
  }
  setTimeout(poll,document.hidden?1000:200);
}
poll();

/* keyboard shortcuts (not while typing) */
document.addEventListener("keydown",e=>{
  const tag=(e.target.tagName||"").toLowerCase();
  if(tag==="input"||tag==="select"||tag==="textarea"||e.metaKey||e.ctrlKey||e.altKey)return;
  const k=e.key.toLowerCase();
  if(k==="f")toggleFs();
  else if(k==="t")toggleTheme();
  else if(k==="p")togglePause();
  else if(k==="d")diag.open=!diag.open;
  else if(k==="z"){if(!e.repeat)hwButton("left",true);}
  else if(k==="x"){if(!e.repeat)hwButton("right",true);}
});
document.addEventListener("keyup",e=>{
  const k=e.key.toLowerCase();
  if(k==="z")hwButton("left",false);
  else if(k==="x")hwButton("right",false);
});
</script>
</body></html>
"""
