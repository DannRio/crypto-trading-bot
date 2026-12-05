"use strict";
const $ = (selector) => document.querySelector(selector);
const $$ = (selector) => [...document.querySelectorAll(selector)];
const state = {token: null, status: null, job: null, connected: false, initializedConfig: false, selectedSymbol: null};
const escape = (value) => String(value ?? "—").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
const number = (value, digits=2) => value == null || !Number.isFinite(Number(value)) ? "—" : Number(value).toLocaleString(undefined,{minimumFractionDigits:digits,maximumFractionDigits:digits});
const price = (value) => value == null ? "—" : Number(value).toLocaleString(undefined,{maximumSignificantDigits:8});
const timeText = (value) => value ? new Date(value).toLocaleString(undefined,{month:"short",day:"numeric",hour:"2-digit",minute:"2-digit",second:"2-digit",timeZone:state.status?.config?.timezone||"America/Halifax"}) : "—";
const short = (value) => String(value ?? "").replaceAll("_"," ");
const tone = (value) => Number(value) > 0 ? "positive-text" : Number(value) < 0 ? "negative-text" : "";
const statuses = {READY:"positive",WATCH:"amber-pill",BLOCKED:"red-pill",ERROR:"red-pill",EXPIRED:"muted",NO_TRADE:"muted"};
const badge = (value) => `<span class="pill ${statuses[value] || "muted"}">${escape(short(value))}</span>`;
function notice(message, bad=false){const el=$(bad?"#failure":"#notice");el.textContent=message;el.hidden=!message;}
async function request(path, options={}) {
  const headers={...(options.body?{"Content-Type":"application/json","X-CSRF-Token":state.token}:{}),...options.headers};
  const response=await fetch(path,{...options,headers,cache:"no-store"});
  const result=await response.json();
  if(!response.ok){const detail=result.detail;throw new Error(typeof detail==="string"?detail:JSON.stringify(detail || result));}
  return result;
}
function route(){
  let page=location.hash.slice(1)||"overview";
  if(!["overview","signals","research","journal","operations"].includes(page))page="overview";
  $$(".page").forEach(el=>el.hidden=el.id!==page);
  $$("nav a").forEach(el=>el.classList.toggle("active",el.dataset.page===page));
  $("#page-label").textContent=({overview:"Overview",signals:"Market signals",research:"Research lab",journal:"Trade journal",operations:"Operations"})[page];
}
function signalState(row){
  const now=state.status?.server_ms||Date.now();
  if(row.status==="READY" && row.expires_ms && now>=row.expires_ms)return "EXPIRED";
  return row.status || "ERROR";
}
function analysisUnavailable(row){
  return row.status==="ERROR" || (row.status==="BLOCKED" && (!row.signal || row.signal.regime==="UNKNOWN"));
}
function renderScanDiagnostics(scan,rows){
  const box=$("#scan-diagnostics"), unavailable=rows.filter(analysisUnavailable);
  box.hidden=!scan;
  $("#export-scan").disabled=!scan;
  if(!scan)return;
  const previous=scan.config_hash && scan.config_hash!==state.status?.config_hash;
  const counts=["READY","WATCH","NO_TRADE","BLOCKED","EXPIRED","ERROR"].map(status=>`${rows.filter(row=>signalState(row)===status).length} ${short(status).toLowerCase()}`).join(" · ");
  const reasons=new Map();
  for(const row of unavailable){const reason=row.reasons?.[0]||"No diagnostic reason was recorded";reasons.set(reason,(reasons.get(reason)||0)+1);}
  const explanation=!rows.length ? (scan.complete===false?"Waiting for contract analysis to complete.":"No eligible contracts were returned. Check the saved universe, market availability and turnover filter.") : unavailable.length===rows.length ? "The scanner could not evaluate any setup. Resolve the data or discovery failures shown below." : unavailable.length ? "Some contracts could not be evaluated. Their failures are separate from valid no-trade decisions." : "A completed analysis can legitimately produce no entry. READY requires a fresh event and all execution checks.";
  box.classList.toggle("scan-warning",Boolean(unavailable.length||previous));
  box.innerHTML=`${previous?'<p><strong>Results from the previous configuration.</strong> Run Scan markets to evaluate the saved universe.</p>':""}<strong>${unavailable.length?`${unavailable.length} of ${rows.length} contracts unavailable`:`${rows.length} contracts evaluated`}${scan.complete===false?" · scan in progress":""}</strong><p>${escape(counts)}</p><p>${escape(explanation)}</p>${reasons.size?`<ul>${[...reasons.entries()].sort((a,b)=>b[1]-a[1]).slice(0,5).map(([reason,count])=>`<li><b>${count} ${count===1?"contract":"contracts"}:</b> ${escape(reason)}</li>`).join("")}</ul>`:""}`;
}
function renderSignals(){
  const scan=state.status?.last_scan || state.status?.account?.latest_scan;
  const rows=scan?.results||[];
  renderScanDiagnostics(scan,rows);
  $("#ready-count").textContent=rows.filter(row=>signalState(row)==="READY").length;
  const progress=state.status?.scan_progress;
  $("#scan-time").textContent=state.status?.scanning ? `Scanning ${progress?.completed||0} / ${progress?.total||"…"} contracts` : scan ? `Last scan ${timeText(scan.finished_ms)} · ${rows.length} contracts` : "No scan yet";
  const search=$("#symbol-filter").value.trim().toUpperCase(), filter=$("#status-filter").value;
  const filtered=rows.filter(row=>(!search||row.symbol.includes(search))&&(!filter||signalState(row)===filter));
  $("#signals-body").innerHTML=filtered.length?filtered.map(row=>{
    const sig=row.signal||{},plan=row.plan||{},status=signalState(row),unavailable=analysisUnavailable(row);
    const setup=unavailable?"Analysis unavailable":short(sig.setup||(status==="WATCH"?"Waiting for entry event":"No supported setup"));
    const reason=(row.reasons||[]).join(" · ");
    return `<tr><td><strong>${escape(row.symbol)}</strong><small>${escape(unavailable?"Data unavailable":sig.regime||"—")}</small></td><td>${badge(status)}<small class="scan-reason">${escape(reason)}</small><small>${row.admitted?"Paper entry queued":row.admitted===false?escape(row.admission_reason||"Not admitted"):""}</small></td><td>${escape(sig.direction||"—")}<small>${escape(setup)}</small></td><td>${price(plan.entry??sig.entry)}</td><td>${price(plan.stop??sig.stop)}<small>${price(plan.target??sig.target)}</small></td><td>${plan.net_reward_risk?number(plan.net_reward_risk)+" R":"—"}</td><td><button class="text-button signal-open" data-symbol="${escape(row.symbol)}">Inspect ↗</button></td></tr>`;
  }).join(""):`<tr><td colspan="7" class="empty">${rows.length?"No contracts match these filters.":"Scan markets to evaluate current futures contracts."}</td></tr>`;
  if(state.selectedSymbol)renderSignalDetail(rows.find(row=>row.symbol===state.selectedSymbol));
}
function renderSignalDetail(row){
  const box=$("#signal-detail");
  if(!row){box.hidden=true;return;}
  box.hidden=false;
  const sig=row.signal||{},p=row.plan||{};
  box.innerHTML=`<h2>${escape(row.symbol)} &nbsp; ${badge(signalState(row))}</h2><ul>${(row.reasons||[]).map(r=>`<li>${escape(r)}</li>`).join("")}${row.admission_reason?`<li>${escape(row.admission_reason)}</li>`:""}</ul><div class="detail-metrics"><div><span>CONTRACTS</span><strong>${p.contracts??"—"}</strong></div><div><span>ESTIMATED STOP LOSS</span><strong>${number(p.risk_usdt)} USDT</strong></div><div><span>INITIAL MARGIN</span><strong>${number(p.margin_usdt)} USDT</strong></div><div><span>COST RESERVE</span><strong>${number(p.estimated_cost_usdt)} USDT</strong></div><div><span>OBSERVED</span><strong>${escape(timeText(row.observed_ms))}</strong></div><div><span>QUOTE / PLAN VALID UNTIL</span><strong>${escape(timeText(row.expires_ms))}</strong></div><div><span>CONTRACT MULTIPLIER</span><strong>${price(p.multiplier||row.instrument?.multiplier)}</strong></div><div><span>FEE ASSUMPTION / SIDE</span><strong>${p.fee_rate?number(Number(p.fee_rate)*100,4)+"%":"—"}</strong></div></div><details><summary>Indicator observations</summary><pre>${escape(JSON.stringify(sig.features||{},null,2))}</pre></details>`;
  if(row.history?.length)box.innerHTML+=`<h3 class="history-heading">Candle history received</h3><p class="footnote">Counts alone do not establish valid history. Closed timestamps, continuity, freshness and OHLC values must also pass.</p><div class="table-wrap"><table><thead><tr><th>Timeframe</th><th>Received / required</th><th>First candle opens</th><th>Last candle opens</th><th>Requested closed through</th></tr></thead><tbody>${row.history.map(h=>`<tr><td>${escape(h.minutes)}m</td><td>${escape(h.received_bars)} / ${escape(h.required_bars)}</td><td>${escape(timeText(h.first_open_ms))}</td><td>${escape(timeText(h.last_open_ms))}</td><td>${escape(timeText(h.requested_to_ms))}</td></tr>`).join("")}</tbody></table></div>`;
}
function renderChart(trades){
  $("#trade-count").textContent=`${trades.length} RECENT TRADES`;
  if(!trades.length)return;
  const recent=trades.slice(0,20).reverse(), values=recent.map(t=>Number(t.net_pnl));
  const max=Math.max(...values.map(Math.abs),1),step=530/values.length,w=Math.min(step*.6,35);
  $("#pnl-chart").innerHTML=`<svg viewBox="0 0 620 220" role="img" aria-label="Net profit or loss of the most recent closed paper trades in USDT"><line x1="55" x2="600" y1="110" y2="110" stroke="#40505b"/><line x1="55" x2="600" y1="28" y2="28" stroke="#25313b"/><line x1="55" x2="600" y1="192" y2="192" stroke="#25313b"/><text x="8" y="32" fill="#7c919f" font-size="9">${number(max,0)}</text><text x="26" y="114" fill="#7c919f" font-size="9">0</text><text x="8" y="196" fill="#7c919f" font-size="9">−${number(max,0)}</text>${values.map((v,i)=>`<rect x="${60+i*step+(step-w)/2}" y="${v>=0?110-v/max*80:110}" width="${w}" height="${Math.max(Math.abs(v/max*80),1)}" rx="3" fill="${v>=0?"#6ce8b5":"#ee858d"}"><title>${escape(recent[i].symbol)}: ${number(v)} USDT</title></rect>`).join("")}</svg>`;
}
function renderPositions(account){
  const positions=account.positions||[],pending=account.pending||[];
  $("#position-count").textContent=`${positions.length} OPEN`;
  $("#pending-summary").textContent=pending.length?`${pending.length} pending simulated ${pending.length===1?"entry":"entries"} · reserved before fill`:"No pending entries";
  $("#positions-body").innerHTML=positions.length?positions.map(p=>{
    const pnl=(Number(p.last_mark)-Number(p.entry))*Number(p.contracts)*Number(p.multiplier)*(p.direction==="LONG"?1:-1);
    const stale=(state.status.server_ms-p.last_quote_ms)>Number(state.status.config.risk.max_quote_age_seconds)*1000;
    return `<tr><td><strong>${escape(p.symbol)}</strong><small>${escape(short(p.setup))}</small></td><td><span class="${p.direction==="LONG"?"positive-text":"negative-text"}">${escape(p.direction)}</span><small>${p.contracts} contracts · ${p.leverage}×</small></td><td>${price(p.entry)}<small>${price(p.last_mark)}</small></td><td>${price(p.stop)}<small>${price(p.target)}</small></td><td>${number(p.margin_usdt)}</td><td class="${tone(pnl)}">${number(pnl)}<small>Before exit fee</small></td><td>${badge(p.monitoring_gap?"BLOCKED":stale?"EXPIRED":"READY")}<small>${p.monitoring_gap?"Monitoring gap":stale?"Stale mark":timeText(p.last_quote_ms)}</small></td></tr>`;
  }).join(""):`<tr><td colspan="7" class="empty">No open positions. Paused entries keep existing positions under management.</td></tr>`;
}
function renderTrades(trades){
  $("#trades-body").innerHTML=trades.length?trades.map(t=>`<tr><td><strong>${escape(t.symbol)}</strong><small>${escape(t.direction)}</small></td><td>${escape(timeText(t.entered_ms))}<small>${escape(timeText(t.exited_ms||t.closed_ms))}</small></td><td>${price(t.entry)}<small>${price(t.exit)}</small></td><td>${escape(t.contracts)}</td><td>${number(t.fees??(Number(t.entry_fee)+Number(t.exit_fee)))}</td><td class="${tone(t.net_pnl)}">${number(t.net_pnl)}</td><td>${escape(short(t.exit_reason))}<small>${t.monitoring_gap||t.path_uncertain?"Monitoring gap · path uncertain":"Observed paper exit · funding unverified"}</small></td></tr>`).join(""):`<tr><td colspan="7" class="empty">No closed trades recorded.</td></tr>`;
}
function renderStatus(){
  const s=state.status,c=s.config,book=s.account||{},a=book.account||{},r=book.risk_snapshot||{},cfg=c.risk, equity=Number(r.equity??a.cash);
  $("#connection").textContent=state.connected?"Connected":"Offline";
  const halt=Boolean(a.halted), gap=Boolean(a.reconciliation_required);
  $("#worker-state").textContent=!s.worker_online?"Worker offline":halt?"Admissions halted":s.scanning?"Scanning markets":s.admissions_enabled?"Paper trading active":"Entries paused";
  $("#worker-dot").className=`dot ${!s.worker_online||halt?"red":s.admissions_enabled?"":"amber"}`;
  $("#worker-detail").textContent=halt?(a.halt_reason||"Review account state before resuming"):s.admissions_enabled?"Existing positions are managed before new admissions":book.positions?.length?"Open positions remain under management":"Ready for a scan or paper session";
  if(s.error)notice(s.error,true);else if(gap)notice("A monitoring gap needs review. Earlier stop or target crossings cannot be reconstructed from current quotes.",true);else if(state.connected)notice("",true);
  $("#equity").textContent=number(equity);
  const pnl=equity-Number(a.initial_equity??c.initial_equity);
  $("#equity-note").textContent=`${pnl>=0?"+":""}${number(pnl)} USDT since account start`;
  $("#equity-note").className=tone(pnl);
  $("#free-margin").textContent=number(r.available_margin);
  $("#open-risk").textContent=number(r.open_risk);
  $("#risk-note").textContent=`${number(equity*cfg.max_open_risk)} USDT portfolio limit`;
  const dd=Number(a.peak_equity)>0?Math.max(0,(Number(a.peak_equity)-equity)/Number(a.peak_equity)*100):0;
  $("#drawdown").textContent=`${number(dd)}%`;
  $("#dd-note").textContent=`${number(cfg.max_drawdown*100,0)}% drawdown halt · ${number(cfg.daily_loss_limit*100,0)}% daily loss limit`;
  $("#policy-list").innerHTML=[["Risk per trade",`${number(cfg.risk_per_trade*100)}% of equity`],["Gross exposure limit",`${number(cfg.max_gross_notional,1)}× equity`],["Position limit",`${cfg.max_positions} markets`],["Configured leverage",`${cfg.leverage}× isolated`],["Minimum net reward/risk",`${number(cfg.min_net_reward_risk,1)} R`]].map(([k,v])=>`<dt>${k}</dt><dd>${v}</dd>`).join("");
  renderChart(book.trades||[]);renderPositions(book);renderTrades(book.trades||[]);renderSignals();
  if(!state.initializedConfig){$("#config-symbols").value=c.symbols.join(", ");$("#config-auto").checked=c.auto_universe;$("#config-max").value=c.max_markets;state.initializedConfig=true;}
  const health=[["Worker",s.worker_online?"Online":"Offline"],["Last management update",timeText(s.heartbeat_ms)],["Admission state",s.admissions_enabled?"Enabled":halt?"Halted":"Paused"],["Monitoring review",gap?"Required":"No unresolved monitoring gap"],["Data errors",(s.management_errors||[]).join("; ")||"None reported"],["Last scan",timeText((s.last_scan||book.latest_scan)?.finished_ms)],["Policy fingerprint",s.config_hash?.slice(0,20)],["Funding coverage",book.simulation?.funding_coverage||"UNVERIFIED"],["Real-order access", "Unavailable from this dashboard"]];
  $("#health-grid").innerHTML=health.map(([k,v])=>`<dt>${k}</dt><dd>${escape(v)}</dd>`).join("");
  if(s.backup)$("#backup-status").textContent=`Verified backup: ${s.backup.path} · checksum ${s.backup.sha256?.slice(0,16)}`;
  $("#last-refresh").textContent=`Updated ${timeText(s.server_ms)}`;
  $$("[data-command]").forEach(b=>b.disabled=!s.worker_online||(b.dataset.command==="scan"&&s.scanning)||(b.dataset.command==="start"&&(s.admissions_enabled||halt)));
}
function renderResearch(){
  const job=state.job||{state:"IDLE"};
  $("#research-state").textContent=job.state;
  $("#research-state").className=`pill ${job.state==="FAILED"?"red-pill":job.state==="COMPLETED"?"positive":job.state==="RUNNING"?"amber-pill":"muted"}`;
  $("#research-progress").textContent=job.error||job.progress||"No job in this workstation session";
  $("#research-form button").disabled=job.state==="RUNNING";
  if(job.state==="COMPLETED"){
    const r=job.result,summary=r.summary||{};
    $("#research-result").innerHTML=`<h3>${escape(r.run_id)} · ${escape(r.state)}</h3><div class="metrics">${[["Net result",summary.net_pnl," USDT"],["Profit factor",summary.profit_factor,""],["Average net R",summary.average_net_r," R"],["Closed trades",summary.trades,""]].map(([label,value,suffix])=>`<div class="metric"><p>${label}</p><strong>${number(value,label==="Closed trades"?0:2)}${suffix}</strong></div>`).join("")}</div><p class="footnote">Profitability is not certified. Inspect cost stress, sample size, funding omissions and the report assumptions.</p><details><summary>Research evidence and saved files</summary><pre>${escape(JSON.stringify(r,null,2))}</pre></details>`;
  }else if(job.state==="FAILED")$("#research-result").innerHTML=`<p class="empty negative-text">${escape(job.error)}</p>`;
  else if(job.state==="RUNNING")$("#research-result").innerHTML='<p class="empty">Preparing history and replaying the strategy. Progress continues while you use other pages.</p>';
}
async function refresh(){
  try{
    const [status,job]=await Promise.all([request("/api/status"),request("/api/research")]);
    state.status=status;state.job=job;state.connected=true;renderStatus();renderResearch();
  }catch(error){state.connected=false;$("#connection").textContent="Offline";notice(`Connection unavailable: ${error.message}. Refresh the page after the service restarts.`,true);$$("[data-command]").forEach(b=>b.disabled=true);}
}
document.addEventListener("click",async event=>{
  const inspect=event.target.closest(".signal-open");
  if(inspect){state.selectedSymbol=inspect.dataset.symbol;renderSignals();$("#signal-detail").scrollIntoView({behavior:"smooth",block:"nearest"});}
  const button=event.target.closest("[data-command]");
  if(!button)return;
  const action=button.dataset.command;
  const reason=["resume","acknowledge_gap"].includes(action)?$("#recovery-note").value.trim():action==="halt"?"Operator halted new admissions from dashboard":"";
  button.disabled=true;
  try{await request("/api/command",{method:"POST",body:JSON.stringify({action,reason})});notice(`${short(action)} queued. The worker will apply it at the next safe point.`);await refresh();}catch(error){notice(error.message,true);button.disabled=false;}
});
$("#symbol-filter").addEventListener("input",renderSignals);$("#status-filter").addEventListener("change",renderSignals);
$("#research-form").addEventListener("submit",async event=>{
  event.preventDefault();const form=new FormData(event.target);
  try{state.job=await request("/api/research",{method:"POST",body:JSON.stringify({symbol:form.get("symbol").trim().toUpperCase(),start:form.get("start"),end:form.get("end"),download:form.get("download")==="on"})});notice("Research started. This run will keep its own inputs and reports.");renderResearch();}catch(error){notice(error.message,true);}
});
$("#universe-form").addEventListener("submit",async event=>{
  event.preventDefault();const form=new FormData(event.target);
  try{await request("/api/config",{method:"POST",body:JSON.stringify({symbols:form.get("symbols").split(",").map(x=>x.trim().toUpperCase()).filter(Boolean),auto_universe:form.get("auto_universe")==="on",max_markets:Number(form.get("max_markets"))})});state.initializedConfig=false;notice("Universe saved. The worker restarts with entries paused.");await refresh();}catch(error){notice(error.message,true);}
});
$("#export-trades").addEventListener("click",()=>{
  const trades=state.status?.account?.trades||[];
  const blob=new Blob([JSON.stringify({exported_utc:new Date().toISOString(),mode:"paper",funding_coverage:"UNVERIFIED",trades},null,2)],{type:"application/json"});
  const a=document.createElement("a"),url=URL.createObjectURL(blob);a.href=url;a.download=`kucoin-paper-trades-${new Date().toISOString().slice(0,10)}.json`;a.click();URL.revokeObjectURL(url);
});
$("#export-scan").addEventListener("click",()=>{
  const s=state.status,scan=s?.last_scan||s?.account?.latest_scan;
  if(!scan)return;
  const c=s.config;
  const report={exported_utc:new Date().toISOString(),version:s.version,mode:s.mode,config_hash:s.config_hash,universe:{auto_universe:c.auto_universe,max_markets:c.max_markets,symbols:c.symbols,min_turnover_usdt:c.risk.min_turnover_usdt},clock:s.clock,worker_error:s.error,scan};
  const blob=new Blob([JSON.stringify(report,null,2)],{type:"application/json"});
  const a=document.createElement("a"),url=URL.createObjectURL(blob);a.href=url;a.download=`kucoin-scan-diagnostics-${new Date().toISOString().slice(0,10)}.json`;a.click();URL.revokeObjectURL(url);
});
window.addEventListener("hashchange",route);route();
const today=new Date();today.setUTCHours(0,0,0,0);const start=new Date(today);start.setUTCMonth(start.getUTCMonth()-6);
$("#research-form [name=start]").value=start.toISOString().slice(0,10);$("#research-form [name=end]").value=today.toISOString().slice(0,10);
function clock(){ $("#local-clock").textContent=new Date().toLocaleString(undefined,{month:"short",day:"numeric",hour:"2-digit",minute:"2-digit",hour12:false,timeZone:state.status?.config?.timezone||"America/Halifax",timeZoneName:"short"}); }clock();setInterval(clock,30000);
(async()=>{try{state.token=(await request("/api/session")).csrf_token;await refresh();}catch(error){notice(error.message,true);}finally{setInterval(refresh,3000);}})();
