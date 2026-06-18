// ── State ──────────────────────────────────────────────────────────────────
const S = {
  awgConnected: false, scopeConnected: false,
  wave: 'SINE', scopeRows: [], bodeRows: [],
  sweeping: false, recInterval: null,
  gainChart: null, phaseChart: null, previewChart: null
};

// ── Socket.IO ──────────────────────────────────────────────────────────────
const socket = io();
socket.on('connect',    ()=>log('awg-log','[socket] connected','ok'));
socket.on('disconnect', ()=>log('awg-log','[socket] disconnected','err'));
socket.on('awg_status', d=>updateAWGStatus(d));
socket.on('scope_status', d=>updateScopeStatus(d));
socket.on('scope_reading', d=>handleScopeReading(d));
socket.on('sweep_progress', d=>handleSweepProgress(d));
socket.on('sweep_point', d=>handleSweepPoint(d));
socket.on('sweep_done', d=>handleSweepDone(d));
socket.on('log', d=>log(d.target||'bode-log', d.msg, d.level||'info'));

// ── Helpers ────────────────────────────────────────────────────────────────
function log(boxId, msg, level='info') {
  const b = document.getElementById(boxId); if (!b) return;
  const cls = level==='ok'?'l-ok':level==='err'?'l-err':'l-info';
  const ts = new Date().toLocaleTimeString('en',{hour12:false});
  b.innerHTML += `<span class="${cls}">[${ts}] ${msg}</span>\n`;
  b.scrollTop = b.scrollHeight;
}
function clearLog(id) { const b=document.getElementById(id); if(b) b.innerHTML=''; }
function showInnerTab(el, groupClass) {
  el.closest('.card').querySelectorAll('.inner-tab').forEach(t=>t.classList.remove('active'));
  el.classList.add('active');
}
function switchTab(el) {
  document.querySelectorAll('.nav-tab').forEach(t=>t.classList.remove('active'));
  document.querySelectorAll('.tab-panel').forEach(p=>p.classList.remove('active'));
  el.classList.add('active');
  document.getElementById('tab-'+el.dataset.tab).classList.add('active');
}
function selectWave(el) {
  document.querySelectorAll('.wave-btn').forEach(b=>b.classList.remove('active'));
  el.classList.add('active');
  S.wave = el.dataset.wave;
  awgPreview();
}
async function api(path, body) {
  const r = await fetch(path, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
  return r.json();
}
async function apiGet(path) { const r=await fetch(path); return r.json(); }

// ── Ports ──────────────────────────────────────────────────────────────────
async function refreshPorts() {
  const d = await apiGet('/api/ports');
  const sel = document.getElementById('awg-port');
  sel.innerHTML = d.ports.map(p=>`<option>${p}</option>`).join('');
  log('awg-log', `Ports: ${d.ports.join(', ')||'none'}`, 'info');
}
async function refreshVISA() {
  const d = await apiGet('/api/visa_resources');
  const sel = document.getElementById('scope-resource');
  sel.innerHTML = d.resources.map(r=>`<option>${r}</option>`).join('');
  log('scope-log', `VISA: ${d.resources.join(', ')||'none'}`, 'info');
}

// ── AWG Connection ─────────────────────────────────────────────────────────
async function connectAWG() {
  const port = document.getElementById('awg-port').value;
  const baud = +document.getElementById('awg-baud').value;
  const d = await api('/api/awg/connect', {port, baud});
  if (d.ok) { log('awg-log','AWG connected: '+port,'ok'); updateAWGStatus({connected:true,port}); }
  else log('awg-log','AWG connect fail: '+d.error,'err');
}
async function disconnectAWG() {
  const d = await api('/api/awg/disconnect', {});
  log('awg-log', d.ok?'AWG disconnected':'Disconnect err: '+d.error, d.ok?'ok':'err');
  if(d.ok) updateAWGStatus({connected:false});
}
function updateAWGStatus(d) {
  S.awgConnected = !!d.connected;
  const dot = document.getElementById('awg-dot');
  const hdr = document.getElementById('hdr-awg');
  const bdot = document.getElementById('bode-awg-dot');
  const bst = document.getElementById('bode-awg-status');
  if (S.awgConnected) {
    dot.className='status-dot ok'; hdr.textContent='AWG ✓';
    if(bdot) bdot.className='status-dot ok';
    if(bst) bst.textContent=d.port||'connected';
  } else {
    dot.className='status-dot err'; hdr.textContent='AWG ✗';
    if(bdot) bdot.className='status-dot';
    if(bst) bst.textContent='Not connected';
  }
}

// ── AWG Controls ───────────────────────────────────────────────────────────
async function applyAWG() {
  const ch = +document.getElementById('awg-ch').value;
  const freq = +document.getElementById('awg-freq').value;
  const ampl = +document.getElementById('awg-ampl').value;
  const offset = +document.getElementById('awg-offset').value;
  const duty = +document.getElementById('awg-duty').value;
  const d = await api('/api/awg/configure', {channel:ch, waveform:S.wave, frequency:freq, amplitude:ampl, offset, duty_cycle:duty});
  log('awg-log', d.ok?`CH${ch} set: ${freq}Hz ${S.wave}`:'Error: '+d.error, d.ok?'ok':'err');
}
async function setAWGOutput(on) {
  const ch = +document.getElementById('awg-ch').value;
  const d = await api('/api/awg/output', {channel:ch, on});
  if (d.ok) {
    document.getElementById('out-on-btn').className = on?'active-on':'';
    document.getElementById('out-off-btn').className = on?'':'active-off';
  }
  log('awg-log', d.ok?`Output ${on?'ON':'OFF'}`:d.error, d.ok?'ok':'err');
}
async function sendAWGRaw() {
  const cmd = document.getElementById('awg-raw-cmd').value.trim();
  if(!cmd) return;
  const d = await api('/api/awg/raw', {command:cmd});
  const out = document.getElementById('awg-raw-out');
  out.textContent += `> ${cmd}\n${d.response||d.error||''}\n`;
  out.scrollTop = out.scrollHeight;
}

// ── Scope Connection ──────────────────────────────────────────────────────
async function connectScope() {
  const manual = document.getElementById('scope-resource-manual').value.trim();
  const sel = document.getElementById('scope-resource').value;
  const resource = manual || sel;
  const d = await api('/api/scope/connect', {resource});
  if(d.ok){ log('scope-log','Scope connected: '+resource,'ok'); updateScopeStatus({connected:true,resource}); }
  else log('scope-log','Scope connect fail: '+d.error,'err');
}
async function disconnectScope() {
  const d = await api('/api/scope/disconnect', {});
  log('scope-log', d.ok?'Scope disconnected':'Disconnect err: '+d.error, d.ok?'ok':'err');
  if(d.ok) updateScopeStatus({connected:false});
}
function updateScopeStatus(d) {
  S.scopeConnected = !!d.connected;
  const dot = document.getElementById('scope-dot');
  const hdr = document.getElementById('hdr-scope');
  const bdot = document.getElementById('bode-scope-dot');
  const bst = document.getElementById('bode-scope-status');
  if(S.scopeConnected){
    dot.className='status-dot ok'; hdr.textContent='SCOPE ✓';
    if(bdot) bdot.className='status-dot ok';
    if(bst) bst.textContent=d.resource||'connected';
  } else {
    dot.className='status-dot err'; hdr.textContent='SCOPE ✗';
    if(bdot) bdot.className='status-dot';
    if(bst) bst.textContent='Not connected';
  }
}
async function sendScopeRaw() {
  const cmd = document.getElementById('scope-raw-cmd').value.trim();
  const isQ = document.getElementById('scope-query-chk').checked;
  const d = await api('/api/scope/raw', {command:cmd, query:isQ});
  const out = document.getElementById('scope-raw-out');
  out.textContent += `> ${cmd}\n${d.response||d.error||'OK'}\n`;
  out.scrollTop = out.scrollHeight;
}

// ── Scope Recording ────────────────────────────────────────────────────────
function startScopeRecord() {
  const chs = [1,2,3,4].filter(i=>document.getElementById('rec-ch'+i)?.checked);
  const ms = +document.getElementById('rec-interval').value||500;
  // Build header if empty
  if(!S.scopeRows.length) buildScopeHeader(chs);
  document.getElementById('rec-start-btn').disabled=true;
  document.getElementById('rec-stop-btn').disabled=false;
  document.getElementById('rec-dot-wrap').style.display='inline-flex';
  S.recInterval = setInterval(()=>readScope(chs), ms);
  log('scope-log','Recording started','ok');
}
function stopScopeRecord() {
  clearInterval(S.recInterval); S.recInterval=null;
  document.getElementById('rec-start-btn').disabled=false;
  document.getElementById('rec-stop-btn').disabled=true;
  document.getElementById('rec-dot-wrap').style.display='none';
  document.getElementById('rec-status').textContent='Stopped – '+S.scopeRows.length+' rows';
  log('scope-log','Recording stopped','info');
}
async function readScope(chs) {
  const d = await api('/api/scope/measure', {channels:chs});
  if(d.error){ log('scope-log',d.error,'err'); return; }
  handleScopeReading(d);
}
function buildScopeHeader(chs) {
  const tr = document.getElementById('scope-thead');
  tr.innerHTML = '<th>#</th><th>Time</th>' + chs.map(c=>`<th>CH${c} Freq (Hz)</th><th>CH${c} Vpp</th><th>CH${c} Vrms</th>`).join('');
}
function handleScopeReading(d) {
  const ts = new Date().toLocaleTimeString('en',{hour12:false});
  const row = {ts, ...d};
  S.scopeRows.push(row);
  const chs = d.channels || Object.keys(d).filter(k=>k.startsWith('ch'));
  if(!document.getElementById('scope-thead').children.length) buildScopeHeader(chs.map(c=>+c.replace('ch','')));
  const tr = document.createElement('tr');
  tr.innerHTML = `<td>${S.scopeRows.length}</td><td>${ts}</td>` +
    (d.channels||[]).map(ch=>{
      const m = d[`ch${ch}`]||{};
      return `<td>${fmtNum(m.freq)}</td><td>${fmtNum(m.vpp)}</td><td>${fmtNum(m.vrms)}</td>`;
    }).join('');
  document.getElementById('scope-tbody').prepend(tr);
  document.getElementById('rec-count').textContent = S.scopeRows.length+' rows';
  document.getElementById('rec-status').textContent = 'Last: '+ts;
}
function fmtNum(v) { return v==null?'–':Number(v).toPrecision(4); }
function clearScopeTable() {
  S.scopeRows=[];
  document.getElementById('scope-tbody').innerHTML='';
  document.getElementById('scope-thead').innerHTML='';
  document.getElementById('rec-count').textContent='0 rows';
}
function exportScopeCSV() {
  if(!S.scopeRows.length){alert('No data');return;}
  const keys = Object.keys(S.scopeRows[0]);
  const csv = [keys.join(','), ...S.scopeRows.map(r=>keys.map(k=>r[k]??'').join(','))].join('\n');
  downloadCSV(csv,'scope_readings.csv');
}

// ── Bode Sweep ─────────────────────────────────────────────────────────────
async function startSweep() {
  if(!S.awgConnected||!S.scopeConnected){alert('Connect both AWG and Scope first');return;}
  S.sweeping=true; S.bodeRows=[];
  document.getElementById('bode-start-btn').disabled=true;
  document.getElementById('bode-stop-btn').disabled=false;
  clearBodePlots();
  const body = {
    f_start: +document.getElementById('p-fstart').value,
    f_stop:  +document.getElementById('p-fstop').value,
    points:  +document.getElementById('p-points').value,
    amplitude: +document.getElementById('p-amp').value,
    awg_channel: +document.getElementById('p-awgch').value,
    ref_channel: +document.getElementById('p-refch').value,
    dut_channel: +document.getElementById('p-dutch').value,
    settle_ms:   +document.getElementById('p-settle').value,
    auto_scale: document.getElementById('p-auto').checked
  };
  log('bode-log',`Sweep: ${body.f_start}–${body.f_stop}Hz, ${body.points}pts`,'info');
  const d = await api('/api/bode/sweep', body);
  if(d.error){ log('bode-log','Sweep error: '+d.error,'err'); sweepFinished(); }
}
async function stopSweep() {
  await api('/api/bode/stop', {});
  log('bode-log','Stop requested','info');
}
function sweepFinished() {
  S.sweeping=false;
  document.getElementById('bode-start-btn').disabled=false;
  document.getElementById('bode-stop-btn').disabled=true;
}
function handleSweepProgress(d) {
  const pct = Math.round((d.done/d.total)*100);
  document.getElementById('sweep-bar').style.width=pct+'%';
  document.getElementById('sweep-label').textContent=`${d.done}/${d.total} pts – ${d.freq_hz?.toFixed(1)} Hz`;
}
function handleSweepPoint(d) {
  S.bodeRows.push(d);
  document.getElementById('bode-pts').textContent=S.bodeRows.length+' pts';
  addBodePoint(d.freq_hz, d.gain_db, d.phase_deg);
  log('bode-log',`${d.freq_hz.toFixed(1)} Hz  |  ${d.gain_db.toFixed(2)} dB  ${d.phase_deg.toFixed(1)}°`,'info');
}
function handleSweepDone(d) {
  log('bode-log','Sweep complete – '+d.points+' points','ok');
  sweepFinished();
}

// ── Bode Charts ────────────────────────────────────────────────────────────
function chartDefaults(yLabel) {
  return {
    type:'line', data:{datasets:[{data:[],borderColor:'#4f8ef7',borderWidth:2,pointRadius:3,pointBackgroundColor:'#4f8ef7',tension:0}]},
    options:{animation:false,responsive:true,maintainAspectRatio:false,
      plugins:{legend:{display:false},tooltip:{callbacks:{label:c=>`${yLabel}: ${c.parsed.y.toFixed(2)}`}}},
      scales:{
        x:{type:'logarithmic',title:{display:true,text:'Frequency (Hz)',color:'#64748b'},grid:{color:'#1e2138'},ticks:{color:'#64748b',font:{size:10}}},
        y:{title:{display:true,text:yLabel,color:'#64748b'},grid:{color:'#1e2138'},ticks:{color:'#64748b',font:{size:10}}}
      }}
  };
}
function initCharts() {
  S.gainChart  = new Chart(document.getElementById('gainChart').getContext('2d'),  chartDefaults('Gain (dB)'));
  S.phaseChart = new Chart(document.getElementById('phaseChart').getContext('2d'), chartDefaults('Phase (°)'));
}
function addBodePoint(freq, gain, phase) {
  S.gainChart.data.datasets[0].data.push({x:freq,y:gain});
  S.phaseChart.data.datasets[0].data.push({x:freq,y:phase});
  S.gainChart.update('none'); S.phaseChart.update('none');
}
function clearBodePlots() {
  S.bodeRows=[];
  if(S.gainChart)  { S.gainChart.data.datasets[0].data=[];  S.gainChart.update('none'); }
  if(S.phaseChart) { S.phaseChart.data.datasets[0].data=[];S.phaseChart.update('none'); }
  document.getElementById('bode-pts').textContent='0 pts';
}
function exportBodeCSV() {
  if(!S.bodeRows.length){alert('No data');return;}
  const csv=['freq_hz,gain_db,phase_deg', ...S.bodeRows.map(r=>`${r.freq_hz},${r.gain_db},${r.phase_deg}`)].join('\n');
  downloadCSV(csv,'bode_plot.csv');
}
function downloadCSV(csv, filename) {
  const a=document.createElement('a');
  a.href='data:text/csv;charset=utf-8,'+encodeURIComponent(csv);
  a.download=filename; document.body.appendChild(a); a.click(); a.remove();
}

// ── AWG Waveform Preview ───────────────────────────────────────────────────
function awgPreview() {
  const freq = +document.getElementById('awg-freq').value||1000;
  const ampl = +document.getElementById('awg-ampl').value||1;
  const offset = +document.getElementById('awg-offset').value||0;
  const duty = +document.getElementById('awg-duty').value||50;
  const N = 200, pts = [];
  for(let i=0;i<N;i++){
    const t=i/N, ph=2*Math.PI*t;
    let v=0;
    const w=S.wave;
    if(w==='SINE') v=ampl/2*Math.sin(ph);
    else if(w==='PARTIALSINE') v=ampl/2*Math.max(0,Math.sin(ph));
    else if(w==='SQUARE'||w==='PULSE') v=(t%1<(duty/100)?1:-1)*ampl/2;
    else if(w==='TRIANGLE') v=(2*ampl/2)*Math.abs(2*(t%1)-1)-ampl/2;
    else if(w==='NOISE') v=(Math.random()-0.5)*ampl;
    else if(w==='CMOS') v=(t%1<(duty/100)?ampl/2:0);
    else if(w==='DC') v=ampl/2;
    else if(w==='HALFWAVE') v=ampl/2*Math.max(0,Math.sin(ph));
    else if(w==='FULLWAVE') v=ampl/2*Math.abs(Math.sin(ph));
    else if(w==='POSLADDER'){const s=Math.floor((t%1)*4)/3;v=(s-0.5)*ampl;}
    else if(w==='NEGLADDER'){const s=Math.floor((t%1)*4)/3;v=(0.5-s)*ampl;}
    else if(w==='EXPRISE') v=ampl*(Math.exp(t%1)-1)/(Math.E-1)-ampl/2;
    else if(w==='EXPDECAY') v=ampl*(1-Math.exp(t%1))/(1-1/Math.E)-ampl/2;
    else if(w==='MULTITONE') v=ampl/4*(Math.sin(ph)+Math.sin(3*ph)+Math.sin(5*ph));
    else if(w==='SINC'){const x=(t%1-0.5)*8*Math.PI;v=x===0?ampl/2:ampl/2*Math.sin(x)/x;}
    else if(w==='LORENZ') v=ampl/2*Math.sin(ph)*Math.cos(0.5*ph);
    else v=0;
    pts.push(v+offset);
  }
  const lbl = document.getElementById('awg-preview-label');
  if(lbl) lbl.textContent=`${freq>=1e6?(freq/1e6).toFixed(2)+'M':freq>=1e3?(freq/1e3).toFixed(2)+'k':freq}Hz — ${S.wave} — ${ampl.toFixed(2)} Vpp`;
  if(!S.previewChart){
    const ctx=document.getElementById('awgPreviewChart').getContext('2d');
    S.previewChart=new Chart(ctx,{type:'line',data:{labels:pts.map((_,i)=>i),datasets:[{data:pts,borderColor:'#4f8ef7',borderWidth:1.5,pointRadius:0,tension:0.3}]},
    options:{animation:false,responsive:true,maintainAspectRatio:false,plugins:{legend:{display:false}},
    scales:{x:{display:false},y:{border:{color:'#2e3250'},grid:{color:'#1e2138'},ticks:{color:'#64748b',font:{size:10}}}}}});
  } else {
    S.previewChart.data.datasets[0].data=pts;
    S.previewChart.update('none');
  }
}

// ── Init ───────────────────────────────────────────────────────────────────
window.addEventListener('DOMContentLoaded', ()=>{
  initCharts();
  awgPreview();
  refreshPorts();
  refreshVISA();
  // Poll status every 5s
  setInterval(async()=>{
    const d = await apiGet('/api/status');
    if(d.awg) updateAWGStatus(d.awg);
    if(d.scope) updateScopeStatus(d.scope);
  }, 5000);
});
