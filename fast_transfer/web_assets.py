"""Self-contained, offline web UI. All untrusted values are rendered as text nodes."""

HTML = r'''<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
  <meta name="color-scheme" content="light"><meta name="referrer" content="no-referrer">
  <title>传输任务 · fast-transfer</title>
  <link rel="icon" href="data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 32 32'%3E%3Crect width='32' height='32' rx='8' fill='%230e2743'/%3E%3Cpath d='M6 8l7 8-7 8m11-16 7 8-7 8' fill='none' stroke='%2348e4bf' stroke-width='4'/%3E%3C/svg%3E">
  <link rel="stylesheet" href="/app.css">
  <script defer src="/app.js"></script>
</head>
<body>
<svg aria-hidden="true" class="symbols" xmlns="http://www.w3.org/2000/svg">
 <symbol id="mark" viewBox="0 0 40 40"><path d="M4 7h10l11 13-11 13H4l11-13z" fill="#52e5c1"/><path d="M19 7h7l11 13-11 13h-7l11-13z" fill="currentColor"/></symbol>
 <symbol id="grid" viewBox="0 0 24 24"><rect x="3" y="3" width="7.2" height="7.2" rx="1.6"/><rect x="13.8" y="3" width="7.2" height="7.2" rx="1.6"/><rect x="3" y="13.8" width="7.2" height="7.2" rx="1.6"/><rect x="13.8" y="13.8" width="7.2" height="7.2" rx="1.6"/></symbol>
 <symbol id="wave" viewBox="0 0 24 24"><path d="M2 12h5l3-9 4 18 3-9h5"/></symbol>
 <symbol id="alert" viewBox="0 0 24 24"><path d="M12 3 2 20h20zM12 9v4m0 3v.1"/></symbol>
 <symbol id="check" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="m8 12 3 3 5-6"/></symbol>
 <symbol id="sync" viewBox="0 0 24 24"><path d="M20 11a8 8 0 0 0-14-4l-2 3m0-6v6h6M4 13a8 8 0 0 0 14 4l2-3m0 6v-6h-6"/></symbol>
 <symbol id="magnify" viewBox="0 0 24 24"><circle cx="10" cy="10" r="6.7"/><path d="m15 15 6 6"/></symbol>
 <symbol id="drive" viewBox="0 0 24 24"><path d="M2 13h20l-3-9H5l-3 9v6a1 1 0 0 0 1 1h18a1 1 0 0 0 1-1v-6M6 16.5h1m3 0h1"/></symbol>
 <symbol id="lock" viewBox="0 0 24 24"><rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3m-4 4v3"/></symbol>
 <symbol id="copy" viewBox="0 0 24 24"><rect x="8" y="8" width="13" height="13" rx="2"/><path d="M16 5V4a1 1 0 0 0-1-1H4a1 1 0 0 0-1 1v11a1 1 0 0 0 1 1h1"/></symbol>
 <symbol id="folder" viewBox="0 0 24 24"><path d="M3 7a2 2 0 0 1 2-2h5l2 3h7a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2z"/></symbol>
 <symbol id="help" viewBox="0 0 24 24"><circle cx="12" cy="12" r="9"/><path d="M9 9a3 3 0 1 1 5 2l-2 2v1m0 3v.1"/></symbol>
</svg>
<div class="app">
 <aside class="rail">
  <div class="brand"><svg class="logo"><use href="#mark"/></svg>fast-transfer</div>
  <p class="nav-label">工作区</p>
  <nav aria-label="筛选任务">
   <button data-filter="all" aria-pressed="true"><svg><use href="#grid"/></svg>全部任务<span>0</span></button>
   <button data-filter="active" aria-pressed="false"><svg><use href="#wave"/></svg>进行中<span>0</span></button>
   <button data-filter="attention" aria-pressed="false"><svg><use href="#alert"/></svg>需处理<span>0</span></button>
   <button data-filter="done" aria-pressed="false"><svg><use href="#check"/></svg>已完成<span>0</span></button>
  </nav>
  <div class="rail-end">
   <button id="help-open"><svg><use href="#help"/></svg>使用指南</button>
   <div class="device"><i id="led"></i><div><b id="connection">正在连接</b><small id="build">本地客户端</small></div></div>
  </div>
 </aside>
 <main>
  <div class="heading">
   <div><div class="crumb">本机工作区 <span>/</span> 控制台</div><h1>传输任务</h1></div>
   <div class="toolbar">
    <span id="scope" class="scope"><svg><use href="#lock"/></svg><span>只读</span></span>
    <button class="quiet" id="auto" aria-pressed="true">自动刷新<i></i></button>
    <button class="button" id="refresh"><svg><use href="#sync"/></svg>刷新</button>
    <button class="mobile-help" id="mobile-help" aria-label="使用指南"><svg><use href="#help"/></svg></button>
   </div>
  </div>
  <div id="warning" role="alert" hidden></div>
  <section class="metrics" aria-label="所有任务概况">
   <div class="metric main-metric"><div class="metric-label"><svg><use href="#drive"/></svg>已核验数据</div><div class="figure"><strong id="verified">—</strong><span id="volume"></span></div><progress id="total-progress" value="0" max="100"></progress></div>
   <div class="metric"><div class="metric-label"><svg><use href="#check"/></svg>通过核验的文件</div><div class="figure"><strong id="verified-count">—</strong><span id="file-count"></span></div><small id="counts">读取任务记录中</small></div>
   <button class="metric" id="issues"><div class="metric-label"><svg><use href="#alert"/></svg>需处理任务</div><div class="figure"><strong id="attention-count">—</strong><span>个</span></div><small id="failure-count">查看缺项和原因 →</small></button>
  </section>
  <div class="layout">
   <section class="panel jobs" aria-label="任务列表">
    <div class="panel-header"><h2 id="current">全部任务</h2><span id="total" class="number"></span><label class="search"><svg><use href="#magnify"/></svg><input id="search" type="search" placeholder="搜索名称或 ID" aria-label="搜索名称或 ID"></label></div>
    <div class="columns"><span>任务 / ID</span><span>已核验</span><span>状态</span></div>
    <div id="jobs"></div>
    <footer><span id="updated">等待同步</span><div id="page"></div></footer>
   </section>
   <section class="panel detail" id="detail" aria-label="任务详情"><div class="placeholder">选取任务查看文件详情</div></section>
  </div>
  <div class="note"><span>显示任务记录与本次会话的复验异常。</span><span id="scope-note"></span></div>
 </main>
</div>
<dialog id="confirm"><form method="dialog"><h2 id="confirm-title">确认操作</h2><p id="confirm-text"></p><code id="confirm-id"></code><div class="dialog-actions"><button class="button" value="no" autofocus>返回</button><button class="primary" value="yes" id="confirm-yes">确认</button></div></form></dialog>
<dialog id="guide"><form method="dialog"><h2>使用指南</h2><p>在运行客户端的终端创建本地任务。当前页面只显示已登记的任务。</p><code>ft local submit MANIFEST -o DIR<br>ft local run DIR -b</code><p>可用 <b>ft local label DIR 名称</b> 区分同名的任务，搜索支持显示名称和 ID。</p><p>用 <b>ft local verify DIR</b> 重新核验，或用 <b>ft local report DIR --format tsv</b> 导出上一次记录。</p><p>默认只读。需要操作时，启动控制台时通过 <b>--job</b> 指定完整 ID，再选择允许的操作。关闭页面不影响后台任务。</p><div class="dialog-actions"><button class="primary" autofocus>知道了</button></div></form></dialog>
<div id="toast" role="status" aria-live="polite" hidden></div>
</body>
</html>'''

CSS = r'''
*{box-sizing:border-box}
:root{font-family:Inter,"PingFang SC","Microsoft YaHei","Noto Sans CJK SC",system-ui,sans-serif;font-size:14px;line-height:1.5;color:#192c43;background:#f4f6fa;--ink:#112841;--sub:#617389;--light:#f1f5f8;--line:#e4eaf0;--mint:#008872;--aqua:#0baf91;--nav:#11243b;font-variant-numeric:tabular-nums}
body,h1,h2,h3,p{margin:0}
button,input,select{font:inherit;color:inherit}
button{cursor:pointer;border:none;background:none;padding:0;transition:background-color .16s,border-color .16s,color .16s}
button:disabled{opacity:.48;cursor:default}
button:focus-visible,input:focus-visible{outline:3px solid #389cdd;outline-offset:3px}
svg{display:inline-block;width:18px;height:18px;stroke:currentColor;stroke-width:1.75;fill:none;stroke-linecap:round;stroke-linejoin:round;vertical-align:middle;flex-shrink:0}
.symbols{position:absolute;height:0;width:0}
[hidden]{display:none!important}
.app{display:grid;grid-template-columns:222px minmax(0,1fr);min-height:100vh}
.rail{display:flex;flex-direction:column;position:sticky;top:0;height:100vh;background:linear-gradient(180deg,#112941,var(--nav) 75%);color:#dbe6f2;padding:32px 18px 24px}
.brand{display:flex;gap:9px;align-items:center;color:white;font:700 22px/1.2 Inter,system-ui,sans-serif;letter-spacing:-1.05px;padding-left:6px}
.logo{width:34px;height:34px;stroke:none}
.nav-label{color:#94a9be;font-weight:600;font-size:12px;margin:52px 14px 15px;letter-spacing:1.3px}
nav{display:grid;gap:7px}
nav button,.rail-end button{display:flex;align-items:center;gap:13px;padding:13px 14px;font-weight:500;color:#bccee1;border-radius:9px;white-space:nowrap}
nav button:hover,.rail-end button:hover{background:#ffffff0d}
nav button[aria-pressed=true]{color:#fff;background:#ffffff16;font-weight:650}
nav button[aria-pressed=true] svg{color:#60e1bf}
nav button span{font:550 13px system-ui;color:#acbed2;margin-left:auto}
nav button[aria-pressed=true] span{color:#69e4c4}
.rail-end{margin-top:auto}
.rail-end button{width:100%}
.device{margin-top:15px;padding:21px 12px 0;border-top:1px solid #ffffff1c;display:flex;gap:12px;align-items:center}
.device i{width:8px;height:8px;border-radius:100px;background:#ef9751;box-shadow:0 0 0 5px #ffffff0d}
.device i.ok{background:#58dcbc;box-shadow:0 0 0 5px #36b19424}
.device b{font-size:13px;font-weight:550}
.device small{display:block;color:#a5b9ce;margin-top:3px}
main{padding:36px clamp(20px,3.25vw,60px);width:100%;max-width:1800px;margin:0 auto}
.heading,.toolbar,.scope,.button,.quiet,.panel-header,.figure,.metric-label,footer,.dialog-actions,.file-head,.row-head,.row-bottom,.link-btn,.note,.scope,.actions,.actions button,.tabs,.tabs button{display:flex;align-items:center}
.heading,.row-head,.row-bottom,footer,.file-head,.note{justify-content:space-between;gap:10px}
.crumb{font-size:12px;color:var(--sub);margin-bottom:5px}
.crumb span{padding:0 6px;color:#94a3b5}
h1{font-size:28px;letter-spacing:-.6px;font-weight:730}
h2{font-size:17px;letter-spacing:-.25px}
.toolbar{gap:20px}
.scope,.quiet,.button,.link-btn{gap:7px}
.scope{font-size:13px;color:var(--sub);white-space:nowrap}
.scope svg{width:15px}
.button,.primary,.actions button,.mobile-help{border:1px solid #d7e0e8;background:white;padding:9px 14px;border-radius:8px;font-weight:550;font-size:13px;white-space:nowrap;justify-content:center}
.button:hover,.actions button:hover,footer button:hover,.tabs button:hover{background:#edf4f7}
.mobile-help{display:none}
.quiet{font-size:13px;color:var(--sub);white-space:nowrap}
.quiet i{display:inline-block;background:#c0ced9;border-radius:18px;width:29px;height:17px;position:relative}
.quiet i:after{content:"";position:absolute;background:white;top:3px;left:3px;width:11px;height:11px;border-radius:50%;transition:transform .16s}
.quiet[aria-pressed=true] i{background:#00977f}
.quiet[aria-pressed=true] i:after{transform:translateX(12px)}
.metrics{display:grid;grid-template-columns:1.12fr 1fr 1fr;gap:18px;margin:24px 0}
.metric,.panel{background:white;border:1px solid var(--line);border-radius:15px;box-shadow:0 3px 6px #22345003;min-width:0}
.metric{padding:21px 24px;display:flex;flex-direction:column;align-items:stretch;justify-content:space-between;min-height:143px;text-align:left}
.metric-label{gap:10px;color:var(--sub);font-size:13px;font-weight:500}
.metric-label svg{color:#5370ad}
.main-metric .metric-label svg{color:var(--mint)}
#issues .metric-label svg,#issues.attention strong{color:#b86223}
#issues:hover{border-color:#d2d8e4;box-shadow:0 3px 12px #19283d09}
.metric small{color:var(--sub);font-size:12px}
.figure{margin:9px 0 10px;gap:9px;align-items:baseline;color:var(--sub);font-size:13px;flex-wrap:wrap}
.figure strong{color:var(--ink);font:680 31px/1.15 Inter,system-ui,sans-serif;letter-spacing:-1px}
progress{display:block;appearance:none;border:0;height:6px;width:100%;border-radius:12px;overflow:hidden;background:#e8eef3;accent-color:var(--aqua)}
progress::-webkit-progress-bar{background:#e8eef3}
progress::-webkit-progress-value{background:var(--aqua);border-radius:12px}
progress::-moz-progress-bar{background:var(--aqua);border-radius:12px}
#total-progress{margin:6px 0 4px;height:7px}
.layout{display:grid;grid-template-columns:minmax(0,1.65fr) minmax(310px,1fr);gap:20px;align-items:start}
.panel{overflow:hidden}
.panel-header{gap:8px;padding:19px 22px}
.number{background:#ecf1f6;color:#576a81;border-radius:6px;font:600 12px system-ui;padding:3px 7px}
.search{margin-left:auto;display:flex;align-items:center;border:1px solid #dfe6ee;border-radius:8px;gap:7px;padding:8px 10px;max-width:54%}
.search:focus-within{border-color:#62b7a9;box-shadow:0 0 0 3px #def2f0}
.search svg{width:16px;height:16px;color:var(--sub)}
.search input{border:0;background:none;min-width:0;max-width:160px;font-size:13px}
.search input:focus-visible{outline:none}
.columns,.job{display:grid;grid-template-columns:minmax(0,1fr) minmax(90px,25%) 83px;align-items:center;gap:18px;padding:0 21px}
.columns{background:#f7f9fb;height:38px;color:#677a8f;font-size:12px;font-weight:550;border-block:1px solid #edf0f5}
.columns span:last-child{text-align:right}
.job{width:100%;height:79px;text-align:left;border-bottom:1px solid #eef2f6;position:relative}
.job:hover,.job:focus-visible{background:#f7fafc;outline-offset:-3px}
.job.active{background:#eef9f6;box-shadow:inset 3px 0 #00a287}
.label,.meter,.file-name,.row-title{min-width:0}
.truncate,.label b,.file-name b{display:block;text-overflow:ellipsis;overflow:hidden;white-space:nowrap}
.label b,.file-name b,.row-title{font-weight:600}
.label b{font-size:14px}
.label small,.meta,code{font-family:"SFMono-Regular",Consolas,"Liberation Mono",monospace}
.label small{display:block;color:var(--sub);font-size:11px;margin-top:5px}
.meter>span{display:flex;justify-content:space-between;font-size:12px;gap:3px;margin-bottom:7px}
.meter .pct{color:var(--sub)}
.meter progress{height:5px}
.chip{font-size:12px;display:inline-flex;align-items:center;justify-self:end;justify-content:center;gap:6px;font-weight:550;background:#eef2f6;color:#53657a;white-space:nowrap;padding:4px 9px;border-radius:7px;line-height:1.5}
.chip:before{content:"";width:6px;height:6px;border-radius:6px;background:currentColor;opacity:.8}
.chip.good{background:#e2f6ed;color:#067658}
.chip.busy{background:#e6efff;color:#3168b7}
.chip.care{background:#fff0df;color:#a45516}
.chip.bad{background:#fdebed;color:#b23d4d}
footer{padding:14px 21px;color:var(--sub);font-size:12px}
footer div,.tabs{display:flex;gap:7px;align-items:center}
footer button,.tabs button{font-size:12px;padding:4px 7px;color:var(--sub);border-radius:5px}
.detail{padding:22px}
.row-head{margin-bottom:19px}
.row-title{font-size:16px;line-height:1.6;overflow-wrap:anywhere}
.link-btn{font-size:12px;color:var(--sub);margin-top:4px;max-width:100%}
.link-btn:hover{color:var(--mint)}
.link-btn svg{height:15px;width:15px}
.row-bottom{margin:22px 0 9px;color:var(--sub);font-size:12px}
.row-bottom b{color:var(--ink);font-size:13px}
.explain{font-size:12px;color:#506879;background:#f4f7fa;padding:11px 13px;border-radius:8px;line-height:1.75;margin-top:17px;overflow-wrap:anywhere}
.explain.care{color:#884318;background:#fff4e6}
.actions{gap:7px;margin-top:14px;flex-wrap:wrap}
.actions button{padding:7px 13px}
.primary,.actions button.primary{background:#027d69;border:1px solid #027d69;color:white}
.primary:hover,.actions button.primary:hover{background:#006751}
.actions button.danger,.danger{color:#ac3248;border-color:#edccd3;background:white}
.file-head{margin:20px 0 8px;border-top:1px solid var(--line);padding-top:18px}
.file-head b{font-weight:650}
.tabs button[aria-pressed=true]{background:#e5f5f1;color:#037a68}
.files{max-height:320px;overflow:auto}
.file{display:flex;gap:8px;justify-content:space-between;align-items:flex-start;padding:13px 0;border-bottom:1px solid #edf1f5}
.file:last-child{border:0;padding-bottom:4px}
.file-name b{font-size:13px}
.file-name small{font-size:12px;color:var(--sub);display:block;overflow-wrap:anywhere;margin-top:4px}
.file-name small.problem{color:#ac4a2a}
.file .chip{font-size:11px;padding:3px 7px}
.placeholder{display:flex;align-items:center;justify-content:center;text-align:center;flex-direction:column;min-height:184px;padding:24px 16px;color:var(--sub);font-size:13px;gap:12px;line-height:1.7}
.placeholder svg{width:32px;height:32px;color:#85a3b7}
.placeholder strong{color:var(--ink);font-size:15px}
.note{font-size:12px;color:var(--sub);padding:18px 2px}
#warning,#toast{padding:13px 18px;background:#fff1e2;color:#894414;border-radius:9px;margin:14px 0;font-size:13px}
#toast{position:fixed;bottom:12px;left:50%;transform:translateX(-50%);background:var(--nav);color:white;z-index:10;box-shadow:0 10px 32px #00122240;max-width:90vw}
dialog{padding:26px;border:1px solid var(--line);border-radius:16px;color:var(--ink);width:min(90%,440px);box-shadow:0 16px 60px #00122222}
dialog::backdrop{background:#0a213d70}
dialog p{margin:14px 0;color:#52657a;font-size:14px;line-height:1.8}
code{display:block;background:#f0f4f8;padding:12px;border-radius:7px;font-size:12px;overflow-wrap:anywhere}
.dialog-actions{justify-content:flex-end;gap:8px;margin-top:22px}
@media(max-width:1260px){.app{grid-template-columns:190px minmax(0,1fr)}.rail{padding:28px 12px}.brand{font-size:20px}.layout,.metrics{gap:14px}.columns,.job{gap:10px;padding-inline:16px}.panel-header,.detail,.metric{padding:18px}.layout{grid-template-columns:minmax(0,1.55fr) minmax(280px,1fr)}main{padding:30px 25px}}
@media(max-width:1070px){.app{display:block}.rail{position:static;height:auto;display:flex;flex-direction:row;align-items:center;justify-content:space-between;gap:14px;padding:14px 23px}.brand{padding:0}.nav-label,.device,.rail-end{display:none}nav{display:flex;gap:5px}nav button{padding:10px 13px;gap:8px;font-size:13px}.mobile-help{display:block;padding:8px}.toolbar{gap:11px}.metrics{margin:18px 0}.metric{min-height:131px}.figure strong{font-size:28px}}
@media(max-width:880px){.layout{grid-template-columns:1fr}.files{max-height:360px}.rail nav svg{display:none}.columns,.job{padding-inline:20px;grid-template-columns:minmax(0,1fr) minmax(75px,26%) 89px}.job{height:69px}.metric{padding:15px}.note{flex-wrap:wrap}.detail{scroll-margin-top:10px}}
@media(max-width:680px){.rail{padding:14px;display:block}.brand{margin:0 0 12px 1px;font-size:19px}.logo{width:27px;height:27px}nav{justify-content:space-between;gap:2px}nav button{padding:7px 8px;gap:6px;font-size:12px}nav button span{font-size:11px}main{padding:17px 13px}.crumb,.scope svg,.toolbar #refresh svg,.nav-label,.metric-label svg{display:none}.scope{position:absolute;right:15px;top:18px;color:#c0dbf1}.toolbar{gap:8px}.button,.primary,.mobile-help{font-size:12px;padding:7px 10px}.mobile-help{padding:6px}.quiet{font-size:12px;gap:5px}h1{font-size:22px}h2{font-size:16px}.metrics{grid-template-columns:1fr 1fr;gap:9px;margin:13px 0}.metric{padding:12px 15px;min-height:105px;border-radius:11px}.main-metric{grid-column:span 2;min-height:98px}.metric-label{font-size:12px}.figure{margin:6px 0}.figure strong{font-size:24px}.figure span,.metric small{font-size:11px}.panel-header{padding:13px}.columns,.job{padding-inline:12px;gap:7px;grid-template-columns:minmax(0,1fr) 73px 70px}.meter .pct{display:none}.label b{font-size:13px}.label small{font-size:10px}.chip{font-size:11px;padding:4px 7px}.job{height:66px}.search{max-width:47%;padding:6px 8px}.search input{font-size:12px}footer{padding:12px}.note{padding-top:13px}.panel{border-radius:12px}.detail{padding:16px}}
@media(max-width:390px){nav button{padding:7px 5px;gap:4px}nav button span{display:none}.mobile-help{padding:4px}.metric{padding-inline:12px}.quiet{font-size:11px}.quiet i{width:25px}.quiet[aria-pressed=true] i:after{transform:translateX(8px)}.column,.job{gap:4px}.label small{font-size:9px}.metric small{font-size:10px}.toolbar{gap:6px}}
.empty-btn{color:var(--mint);font-weight:600;padding:8px 16px;margin:0 auto 16px;display:block}
.full-id{overflow-wrap:anywhere;white-space:normal;word-break:break-all}
.meta{font-size:12px}
@media(prefers-reduced-motion:reduce){*{transition:none!important}}
@media(min-width:1071px){.app{background:linear-gradient(to right,var(--nav) 190px,transparent 190px)}}
@media(min-width:1261px){.app{background:linear-gradient(to right,var(--nav) 222px,transparent 222px)}}
'''

JS = r'''
"use strict";
const $ = id => document.getElementById(id);
const states = {check_failed:"复验异常",ready:"待启动",running:"进行中",pausing:"暂停中",paused:"已暂停",interrupted:"已中断",cancelling:"取消中",cancel_pending:"待取消",cancelled:"已取消",complete:"已完成",partial:"部分失败",failed:"失败",unavailable:"不可用",pending:"等待中",verified:"已核验",checking:"复核中",downloading:"下载中"};
const notes = {ready:"任务已保存，等待启动。",running:"后台任务运行中，关闭此页面不会中断下载。",pausing:"已请求暂停，正在等待当前检查点。",paused:"可恢复此任务。已有文件会先重新核验。",interrupted:"工作进程已退出，可从有效的检查点恢复。",cancelling:"已请求取消，等待工作进程停止。",cancel_pending:"需要再次确认取消操作。",cancelled:"任务已永久取消，保留已核验文件。",complete:"所有文件已通过核验。需要确认当前内容时，可重新复验。",partial:"请先检查失败原因。补传会核对已有文件，只获取缺失项。",failed:"没有文件通过核验，请检查来源和目标目录后重试。",unavailable:"目录可能已移动，请在终端检查原任务并重新登记。"};
const errors = {local_file_missing:"文件已缺失，请检查目录或补传。",invalid_range_response:"来源不支持可靠的分段读取。",local_partial_changed:"已保存的分段发生变化。",file_failed:"文件未通过检查，请在终端查询原因。",source_checksum_mismatch:"源文件摘要不匹配，请核对版本与摘要。",local_file_conflict:"同名文件内容冲突，核对后可将旧文件移出。",local_io_or_network_failure:"请检查网络连接和磁盘。",unsafe_local_job:"检查文件所有者和访问权限。",source_changed:"来源版本变化，需要重新核对。",source_access_denied:"来源拒绝访问。",disk_budget_exceeded:"目标磁盘空间不足。",source_size_mismatch:"与预期文件大小不符。",download_deadline:"下载超时。",job_busy:"有其他操作正在执行。",stale_job:"任务状态已变化，请刷新后重新确认。",unauthorized:"会话无效，请使用终端显示的新链接重新打开。",origin_rejected:"仅允许从本机控制台访问。",job_unavailable:"当前任务不可用。",action_not_allowed:"当前会话未授权此操作。"};
const actions = {run:"启动",resume:"恢复",pause:"暂停",retry:"补传",cancel:"取消任务",verify:"离线复验"};
const prompts = {run:"将从已确认的来源启动后台下载。",resume:"将复核已保存的内容，并继续下载未完成的文件。",retry:"将重新检查已有文件，并从已确认的来源获取缺失文件。",pause:"工作进程将在下一个检查点暂停。",cancel:"取消后此任务不可恢复。已核验的文件会保留。",verify:"将重新读取全部本地文件并核对摘要。此操作不会启动下载或改写任务记录。"};
const attention = new Set(["check_failed","failed","partial","interrupted","cancel_pending","unavailable"]);
const active = new Set(["running","pausing","cancelling"]);
const filters={all:()=>true,active:j=>active.has(j.state),attention:j=>attention.has(j.state),done:j=>j.state==="complete"};
const titles={all:"全部任务",active:"进行中",attention:"需处理",done:"已完成"};
const nf = new Intl.NumberFormat("zh-CN");
const state = {all:[],selected:null,filter:"all",query:"",page:0,failed:false,auto:true,loaded:false,visible:8,fetching:false,writing:false,generation:0};
const prefix = "ft-local-session";
let token = location.hash.slice(1);
if(token) {
  history.replaceState(null,"",location.pathname);
  try { sessionStorage.setItem(prefix,token); } catch {}
} else { try { token=sessionStorage.getItem(prefix)||""; } catch {} }
const make = (tag,cls,text) => {const node=document.createElement(tag);if(cls)node.className=cls;if(text!==undefined)node.textContent=text;return node;};
function icon(name) {
  const svg=document.createElementNS("http://www.w3.org/2000/svg","svg");
  const use=document.createElementNS(svg.namespaceURI,"use");
  use.setAttribute("href","#"+name);svg.append(use);svg.setAttribute("aria-hidden","true");return svg;
}
function button(text,cls,fn){const el=make("button",cls,text);el.type="button";el.addEventListener("click",fn);return el;}
function bytes(value){
  let n=Number(value)||0,u=0;
  while(n>=1024&&u<6){n/=1024;u++;}
  return n.toLocaleString("zh-CN",{maximumFractionDigits:u?1:0})+" "+["B","KiB","MiB","GiB","TiB","PiB","EiB"][u];
}
const percent = item => item.total_bytes?Math.floor(100*item.verified_bytes/item.total_bytes):0;
function meter(n){const el=make("progress");el.max=100;el.value=n;el.setAttribute("aria-label","已核验 "+n+"%");return el;}
function badge(s){
  const cls=["verified","complete"].includes(s)?"good":["running","downloading","checking"].includes(s)?"busy":["check_failed","failed","unavailable"].includes(s)?"bad":["partial","interrupted","cancel_pending"].includes(s)?"care":"";
  return make("span","chip "+cls,states[s]||s);
}
function priority(j){return active.has(j.state)?0:attention.has(j.state)?1:j.state==="ready"?2:j.state==="complete"?4:3;}
let toastTimer;
function toast(s){$("toast").textContent=s;$("toast").hidden=false;clearTimeout(toastTimer);toastTimer=setTimeout(()=>$("toast").hidden=true,5200);}
async function api(path,body){
  if(!token)throw Error("unauthorized");
  const headers={Authorization:"Bearer "+token};
  const opts={headers,cache:"no-store",redirect:"error",credentials:"omit",referrerPolicy:"no-referrer"};
  if(body){headers["Content-Type"]="application/json";opts.method="POST";opts.body=JSON.stringify(body);}
  const res=await fetch(path,opts);const data=await res.json();
  if(!res.ok)throw Error(data.reason||"request_failed");
  return data;
}
function latest(row){
  if(!row.verification)return row;
  const v=row.verification;
  const next={...row, recorded_state:row.state, state:v.failed?"check_failed":row.state};
  if(v.failed||row.state==="complete"){
    Object.assign(next,{completed:v.completed,verified_bytes:v.verified_bytes,failed:v.failed});
    if(row.files)next.files=row.files.map(item=>({...item,phase:item.check_phase,reason:item.check_reason}));
  }
  return next;
}
function summary(data){
  const list=data.jobs.map(latest);
  state.all=list.sort((a,b)=>priority(a)-priority(b));
  const sum=k=>list.reduce((sum,j)=>sum+(j[k]||0),0);
  const verified=sum("verified_bytes"), total=sum("total_bytes"), done=sum("completed"), count=sum("total");
  const need=list.filter(filters.attention).length;
  const missing=list.filter(j=>j.state==="unavailable").length;
  $("verified").textContent=bytes(verified);
  $("volume").textContent="/ "+bytes(total);
  $("total-progress").value=total?100*verified/total:0;
  $("total-progress").setAttribute("aria-label","已核验 "+Math.floor($("total-progress").value)+"%");
  $("verified-count").textContent=nf.format(done);
  $("file-count").textContent="/ "+nf.format(count);
  $("counts").textContent=list.filter(filters.done).length+" 个任务已完成";
  $("attention-count").textContent=need;
  $("failure-count").textContent=need?[sum("failed")?sum("failed")+" 个文件失败":"",missing?missing+" 个目录不可用":""].filter(Boolean).join(" · ")||"查看待处理任务 →":"当前没有异常";
  $("issues").classList.toggle("attention",need>0);
  $("issues").disabled=!need;
  $("scope").querySelector("span").textContent=data.actions.length?"限定授权":"只读";
  $("scope-note").textContent=data.actions.length?"已授权操作 · "+data.actions.map(a=>actions[a]).join("、"):"仅查看已登记的本机任务";
  $("build").textContent="客户端 "+data.version;
  for(const btn of document.querySelectorAll("[data-filter]")){
    btn.lastElementChild.textContent=list.filter(filters[btn.dataset.filter]).length;
  }
}
function empty(title,text){
  const el=make("div","placeholder");el.append(icon("folder"),make("strong","",title),make("span","",text));return el;
}
function listJobs(){
  const jobs=state.all.filter(j=>filters[state.filter](j)&&((j.label||"")+" "+j.job_id).toLowerCase().includes(state.query));
  $("current").textContent=titles[state.filter];$("total").textContent=jobs.length;
  for(const el of document.querySelectorAll("[data-filter]"))el.setAttribute("aria-pressed",String(el.dataset.filter===state.filter));
  const pages=Math.max(1,Math.ceil(jobs.length/state.visible));state.page=Math.min(state.page,pages-1);
  const page=jobs.slice(state.page*state.visible,(state.page+1)*state.visible);
  if(!page.some(j=>j.job_id===state.selected)){state.selected=page[0]?.job_id||null;state.failed=false;}
  const container=$("jobs"), frag=document.createDocumentFragment();
  if(!jobs.length){
    if(state.all.length){frag.append(empty("没有匹配的任务","清空搜索框或试试其他筛选条件。"),button("查看全部","empty-btn",()=>filter("all",true)));}
    else {const el=empty("还没有本地任务","在终端提交清单后，任务会显示在这里。");el.append(make("code","","ft local submit MANIFEST -o DIR"));frag.append(el);}
  }
  for(const job of page){
    const selected=job.job_id===state.selected;
    const row=button("","job"+(selected?" active":""),()=>select(job.job_id));
    row.dataset.job=job.job_id;row.setAttribute("aria-pressed",String(selected));
    const label=make("div","label"), title=job.label||"未找到任务目录";
    const name=make("b","",title);name.title=title;
    label.append(name,make("small","","@"+job.job_id.slice(0,12)));
    const m=make("div","meter");
    if(job.total){
      const n=percent(job),legend=make("span");
      legend.append(make("span","",job.completed+"/"+job.total),make("span","pct",n+"%"));
      m.append(legend,meter(n));
    }else m.textContent="—";
    row.append(label,m,badge(job.state));frag.append(row);
  }
  const focus=document.activeElement?.dataset.job;
  container.replaceChildren(frag);
  if(focus)container.querySelector('[data-job="'+focus+'"]')?.focus({preventScroll:true});
  const pager=$("page");pager.replaceChildren();
  if(pages>1){const move=n=>{state.page+=n;listJobs();loadDetail();};
    const prev=button("上一页","",()=>move(-1)),next=button("下一页","",()=>move(1));
    prev.disabled=state.page===0;next.disabled=state.page===pages-1;
    pager.append(prev,make("span","",state.page+1+" / "+pages),next);}
}
function filter(next,clear=false){
  state.filter=next;state.page=0;
  if(clear){state.query="";$("search").value="";}
  listJobs();loadDetail();
}
function select(id){
  $("toast").hidden=true;
  state.selected=id;state.failed=false;listJobs();loadDetail(true);
}
let lastDetail="", lastID="";
let expanded=80;
function renderDetail(job){
  const detail=$("detail"), key=JSON.stringify(job)+state.failed;
  if(lastDetail===key)return;
  const same=lastID===job.job_id;
  if(!same)expanded=80;
  const scroll=same?detail.querySelector(".files")?.scrollTop||0:0;
  lastID=job.job_id;lastDetail=key;
  const frag=document.createDocumentFragment(), head=make("div","row-head");
  head.append(make("h2","","任务详情"),badge(job.state));frag.append(head);
  const title=make("div","row-title",job.label||job.files[0]?.name||"本地任务");frag.append(title);
  const copy=button("@"+job.job_id.slice(0,12),"link-btn meta",async()=>{
    try{await navigator.clipboard.writeText(job.job_id);toast("已复制完整任务 ID");}
    catch{copy.textContent=job.job_id;copy.classList.add("full-id");}
  });
  copy.title="复制完整 ID";copy.setAttribute("aria-label","复制完整 ID");copy.append(icon("copy"));frag.append(copy);
  const info=make("div","row-bottom");info.append(make("b","",percent(job)+"% 已核验"),make("span","",bytes(job.verified_bytes)+" / "+bytes(job.total_bytes)));
  frag.append(info,meter(percent(job)));
  let hint=notes[job.state]||"";
  if(job.verification){
    const v=job.verification, when=new Date(v.generated_at).toLocaleString("zh-CN",{hour12:false});
    const message="离线复验 · "+when+" · "+v.completed+"/"+job.total+" 通过。上次任务记录为「"+states[job.recorded_state]+"」。";
    hint=message+(v.failed?"请先核对异常文件，补齐后再次复验。":"本次复验未发现异常。");
  }
  if(job.active!==null){const f=job.files[job.active];hint=states[f.phase]+" · "+f.name+"  "+bytes(job.current_bytes)+" / "+bytes(f.size);}
  if(job.bytes_per_second){
    const seconds=job.eta_seconds;
    const remain=seconds>3600?Math.ceil(seconds/3600)+" 小时":seconds>90?Math.ceil(seconds/60)+" 分钟":seconds+" 秒";
    hint+=" · "+bytes(job.bytes_per_second)+"/s · 本文件预计还需 "+remain;
  }
  frag.append(make("div","explain"+(attention.has(job.state)?" care":""),hint));
  if(job.actions.length){
    const bar=make("div","actions");
    for(const a of job.actions){
      const text=a==="retry"&&job.state==="complete"?"复核并补齐":actions[a];
      const el=button(text,a==="cancel"?"danger":a==="verify"?"":"primary",()=>confirm(job,a,text));
      el.disabled=state.writing;el.dataset.action=a;bar.append(el);
    }
    frag.append(bar);
  }
  const row=make("div","file-head"),tabs=make("div","tabs");
  row.append(make("b","","文件明细 · "+job.total));
  if(!job.failed)state.failed=false;
  if(job.failed){
    for(const flag of [false,true]){
      const btn=button(flag?"失败 "+job.failed:"全部","",()=>{state.failed=flag;renderDetail(job);});
      btn.setAttribute("aria-pressed",String(state.failed===flag));tabs.append(btn);
    }
    row.append(tabs);
  }
  frag.append(row);
  const files=make("div","files"), rows=job.files.filter(item=>!state.failed||item.phase==="failed");
  let index=0;
  function more(){
    const end=index===0?expanded:index+80;
    for(const item of rows.slice(index,end)){
      const f=make("div","file"),desc=make("div","file-name");
      const name=make("b","",item.name);name.title=item.name;desc.append(name);
      let hint=bytes(item.size);
      if(item.transfer?.resumed_bytes)hint+=" · 从 "+bytes(item.transfer.resumed_bytes)+" 续传";
      if(item.transfer?.route.startsWith("mirror-"))hint+=" · 镜像 "+item.transfer.route.slice(-1);
      desc.append(make("small","",hint));
      if(item.reason)desc.append(make("small","problem",errors[item.reason]||item.reason));
      f.append(desc,badge(item.phase));files.append(f);
    }
    index=end;expanded=end;
    if(index<rows.length){const b=button("再显示 "+Math.min(rows.length-index,80)+" 个文件","empty-btn",()=>{b.remove();more();});files.append(b);}
  }
  more();frag.append(files);detail.replaceChildren(frag);files.scrollTop=scroll;
}
async function loadDetail(jump=false){
  const id=state.selected, generation=++state.generation;
  if(!id){lastDetail="";lastID="";$("detail").replaceChildren(empty("任务详情","在列表中选择一个任务，查看进度和文件。"));return;}
  if(lastID!==id){lastDetail="";$("detail").replaceChildren(empty("正在读取任务",""));}
  try{
    const data=await api("/api/jobs/"+id);
    if(generation!==state.generation||id!==state.selected)return;
    renderDetail(latest(data));
    if(jump&&window.innerWidth<=880)$("detail").scrollIntoView({block:"start",behavior:"smooth"});
  }catch(err){
    if(generation!==state.generation)return;
    lastDetail="";const panel=empty("无法打开任务","请核对目录和挂载。移动任务后可在终端用 ft local register DIR 重新登记。");
    const copy=button("@"+id.slice(0,12)+" · 复制完整 ID","link-btn meta",async()=>{
      try{await navigator.clipboard.writeText(id);toast("已复制完整任务 ID");}
      catch{copy.textContent=id;copy.classList.add("full-id");}
    });
    panel.append(copy);$("detail").replaceChildren(panel);
  }
}
async function refresh(){
  if(state.fetching||state.writing||$("confirm").open)return;
  state.fetching=true;$("refresh").disabled=true;
  try{
    const data=await api("/api/jobs");summary(data);listJobs();
    $("warning").hidden=true;$("led").className="ok";$("connection").textContent="本机已连接";
    $("updated").textContent="更新于 "+new Date().toLocaleTimeString("zh-CN",{hour12:false});
    await loadDetail();state.loaded=true;
  }catch(err){
    $("led").className="";$("connection").textContent="连接断开";
    $("warning").textContent=errors[err.message]||"暂时无法刷新，显示上次读取的任务。请检查客户端是否仍在运行。";$("warning").hidden=false;
    if(err.message==="unauthorized"){setAuto(false);$("jobs").replaceChildren(empty("需要本机会话链接","重新打开终端生成的完整链接。"));}
  }finally{state.fetching=false;$("refresh").disabled=false;}
}
function confirm(job,action,label){
  if(state.writing)return;
  const dialog=$("confirm");dialog.returnValue="no";
  $("confirm-title").textContent=action==="cancel"?"确定取消此任务？":action==="verify"?"重新核验本地文件？":"确定"+label+"此任务？";
  $("confirm-text").textContent=prompts[action];
  $("confirm-id").textContent=(job.label||job.files[0].name)+"   @"+job.job_id.slice(0,12);
  $("confirm-yes").textContent="确认"+label;$("confirm-yes").className=action==="cancel"?"button danger":"primary";
  dialog.onclose=async()=>{
    if(dialog.returnValue!=="yes")return;
    state.writing=true;$("detail").querySelectorAll(".actions button").forEach(b=>b.disabled=true);
    try{
      const result=await api("/api/action",{action,job_id:job.job_id,revision:job.revision,confirm:true});
      if(action!=="verify")toast("@"+job.job_id.slice(0,12)+" · "+label+"请求已提交");
    }catch(err){toast(errors[err.message]||"操作未确认，请检查任务状态。");}
    finally{lastDetail="";state.writing=false;await refresh();}
  };
  dialog.showModal();
}
function setAuto(enabled){state.auto=enabled;$("auto").setAttribute("aria-pressed",String(enabled));}
$("auto").onclick=()=>{setAuto(!state.auto);if(state.auto)refresh();};
$("refresh").onclick=refresh;
$("issues").onclick=()=>filter("attention",true);
$("search").addEventListener("input",e=>{state.query=e.target.value.trim().toLowerCase().replace(/^@/,"");filter(state.filter);});
for(const el of document.querySelectorAll("[data-filter]"))el.addEventListener("click",()=>filter(el.dataset.filter,true));
for(const id of ["help-open","mobile-help"])$(id).onclick=()=>$("guide").showModal();
document.addEventListener("visibilitychange",()=>{if(!document.hidden&&state.auto)refresh();});
setInterval(()=>{if(state.auto&&!document.hidden)refresh();},3000);
refresh();
'''
