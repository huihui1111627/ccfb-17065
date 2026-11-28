"""生成自包含 HTML 报告: 令牌时间线、平台值 vs 真实值、事件标记、对账表。"""
from __future__ import annotations

import json

EVENT_STYLE = {
    'offline':       ('#e74c3c', '掉线'),
    'online':        ('#27ae60', '上线'),
    'crash':         ('#c0392b', '崩溃(持令牌)'),
    'reinit_start':  ('#e67e22', '令牌重建'),
    'drop':          ('#9b59b6', '剔出令牌环'),
    'join':          ('#2980b9', '探测入环'),
    'conflict_start': ('#2c3e50', '地址冲突'),
    'addr_moved':    ('#16a085', '改地址'),
    'sub_lapse':     ('#f39c12', '订阅失效'),
    'token_timeout': ('#8e44ad', '传令牌超时'),
}
MARK_OPS = set(EVENT_STYLE)


def bus_events(bus):
    out = []
    for e in bus.log:
        if e['op'] in MARK_OPS:
            color, label = EVENT_STYLE[e['op']]
            addr = f" addr={e['addr']}" if e['addr'] is not None else ''
            out.append({'t': e['t'], 'kind': e['op'], 'color': color,
                        'label': f"{label}{addr}"})
    return out


def collect_bus(bus):
    traces = []
    for pid, tr in bus.traced.items():
        traces.append({'name': tr['name'], 'actual': tr['actual'],
                       'platform': tr['platform']})
    return {
        'name': bus.name, 'building': bus.building, 'baud': bus.timing.baud,
        'n_devices': sum(1 for d in bus.devices.values()
                         if d and d[0] is not bus.gateway),
        'n_points': sum(1 for _ in bus.all_points()),
        'token': bus.token_series,
        'rotations': [(t, round(r, 3)) for t, r in bus.rotations],
        'wrong': bus.wrong_series,
        'events': bus_events(bus),
        'traces': traces,
    }


HTML = """<!DOCTYPE html>
<html lang="zh">
<head>
<meta charset="utf-8">
<title>令牌总线仿真报告</title>
<style>
 body { font-family: -apple-system, "PingFang SC", sans-serif; margin: 24px;
        background: #fafafa; color: #222; }
 h1 { font-size: 22px; } h2 { font-size: 18px; margin-top: 32px;
        border-left: 4px solid #4682b4; padding-left: 8px; }
 h3 { font-size: 15px; margin-bottom: 4px; }
 table { border-collapse: collapse; margin: 8px 0; font-size: 13px; }
 th, td { border: 1px solid #ccc; padding: 4px 10px; text-align: right; }
 th { background: #eef3f7; } td.l, th.l { text-align: left; }
 canvas { background: #fff; border: 1px solid #ddd; margin: 6px 0; }
 .ok { color: #1a8917; font-weight: bold; }
 .bad { color: #c0392b; font-weight: bold; }
 .bus { background: #fff; border: 1px solid #e0e0e0; border-radius: 8px;
        padding: 12px 16px; margin: 16px 0; }
 .legend { font-size: 12px; color: #555; margin-bottom: 4px; }
 .legend span { display: inline-block; margin-right: 12px; }
 .dot { display: inline-block; width: 9px; height: 9px; border-radius: 50%;
        margin-right: 4px; vertical-align: middle; }
 pre { background: #f4f4f4; padding: 10px; font-size: 13px; overflow-x: auto; }
</style>
</head>
<body>
<h1>园区空调/新风/照明 串口令牌总线仿真报告</h1>
<div id="app"></div>
<script>
const DATA = __DATA__;
const EVENT_KINDS = __EVENT_KINDS__;

function el(tag, attrs, ...kids) {
  const e = document.createElement(tag);
  if (attrs) for (const k in attrs) e.setAttribute(k, attrs[k]);
  for (const k of kids) e.append(k);
  return e;
}

function drawChart(canvas, cfg) {
  const W = cfg.w || 960, H = cfg.h || 200, padL = 52, padR = 12,
        padT = 10, padB = 22;
  canvas.width = W; canvas.height = H;
  const ctx = canvas.getContext('2d');
  const allX = [], allY = [];
  for (const s of cfg.series) for (const p of s.data) {
    allX.push(p[0]); allY.push(p[1]);
  }
  if (!allX.length) return;
  let x0 = Math.min(...allX), x1 = Math.max(...allX);
  let y0 = cfg.y0 !== undefined ? cfg.y0 : Math.min(...allY);
  let y1 = cfg.y1 !== undefined ? cfg.y1 : Math.max(...allY);
  if (y1 === y0) { y1 = y0 + 1; }
  const X = v => padL + (v - x0) / (x1 - x0 || 1) * (W - padL - padR);
  const Y = v => H - padB - (v - y0) / (y1 - y0) * (H - padT - padB);
  ctx.strokeStyle = '#ddd'; ctx.fillStyle = '#888';
  ctx.font = '11px sans-serif'; ctx.lineWidth = 1;
  for (let i = 0; i <= 4; i++) {
    const yv = y0 + (y1 - y0) * i / 4, yp = Y(yv);
    ctx.beginPath(); ctx.moveTo(padL, yp); ctx.lineTo(W - padR, yp); ctx.stroke();
    ctx.fillText(cfg.fmtY ? cfg.fmtY(yv) : yv.toFixed(1), 4, yp + 4);
  }
  for (let i = 0; i <= 6; i++) {
    const xv = x0 + (x1 - x0) * i / 6;
    ctx.fillText(xv.toFixed(0) + 's', X(xv) - 8, H - 6);
  }
  // 事件竖线
  for (const m of (cfg.markers || [])) {
    if (m.t < x0 || m.t > x1) continue;
    ctx.strokeStyle = m.color; ctx.lineWidth = 1.4;
    ctx.beginPath(); ctx.moveTo(X(m.t), padT); ctx.lineTo(X(m.t), H - padB);
    ctx.stroke();
  }
  // 数据
  for (const s of cfg.series) {
    ctx.strokeStyle = s.color; ctx.lineWidth = s.w || 1.2;
    ctx.beginPath();
    let first = true;
    for (const p of s.data) {
      const xp = X(p[0]), yp = Y(p[1]);
      if (first) { ctx.moveTo(xp, yp); first = false; }
      else if (s.step) { ctx.lineTo(xp, Y(s._last)); ctx.lineTo(xp, yp); }
      else ctx.lineTo(xp, yp);
      s._last = p[1];
    }
    ctx.stroke();
  }
}

function legendFor(events) {
  const seen = {};
  const div = el('div', {class: 'legend'});
  for (const ev of events) {
    if (seen[ev.kind]) continue;
    seen[ev.kind] = 1;
    const s = el('span');
    s.append(el('span', {class: 'dot', style: 'background:' + ev.color}));
    s.append(EVENT_KINDS[ev.kind] || ev.kind);
    div.append(s);
  }
  return div;
}

function table(headers, rows) {
  const t = el('table');
  const trh = el('tr');
  for (const h of headers) trh.append(el('th', {class: 'l'}, h));
  t.append(el('thead')).append(trh);
  const tb = el('tbody');
  for (const r of rows) {
    const tr = el('tr');
    for (const c of r) {
      const td = el('td');
      if (typeof c === 'string' && (c.startsWith('OK') || c.includes('一致')))
        td.setAttribute('class', 'ok');
      if (typeof c === 'string' && c.startsWith('FAIL'))
        td.setAttribute('class', 'bad');
      td.append(String(c));
      tr.append(td);
    }
    tb.append(tr);
  }
  t.append(tb);
  return t;
}

const app = document.getElementById('app');

// ---- 任务汇总表 ----
for (const sec of DATA.sections) {
  app.append(el('h2', null, sec.title));
  if (sec.text) app.append(el('pre', null, sec.text));
  if (sec.table) app.append(table(sec.table.headers, sec.table.rows));
}

// ---- 每条总线的图 ----
for (const sc of DATA.scenarios) {
  app.append(el('h2', null, sc.title));
  for (const bus of sc.buses) {
    const div = el('div', {class: 'bus'});
    div.append(el('h3', null,
      `${bus.building} ${bus.name} — ${bus.baud} 波特, ` +
      `${bus.n_devices} 台设备, ${bus.n_points} 个点位`));
    div.append(legendFor(bus.events));

    const c1 = el('canvas');
    div.append(el('div', null, '令牌在谁手里 (y=地址, -1=令牌丢失/重建中)'));
    div.append(c1);
    drawChart(c1, {series: [{data: bus.token, color: '#4682b4', step: true}],
                   markers: bus.events, y0: -1, h: 180,
                   fmtY: v => v.toFixed(0)});

    const c2 = el('canvas');
    div.append(el('div', null, '令牌周期 (秒/圈)'));
    div.append(c2);
    drawChart(c2, {series: [{data: bus.rotations, color: '#6a3d9a'}],
                   markers: bus.events, h: 150});

    const c3 = el('canvas');
    div.append(el('div', null, '平台值与设备真实值不一致的点位数'));
    div.append(c3);
    drawChart(c3, {series: [{data: bus.wrong, color: '#d62728', step: true}],
                   markers: bus.events, y0: 0, h: 150,
                   fmtY: v => v.toFixed(0)});

    for (const tr of bus.traces) {
      const c = el('canvas');
      div.append(el('div', null, '点位 ' + tr.name + ': 真实值 vs 平台值'));
      div.append(c);
      drawChart(c, {series: [
        {data: tr.actual, color: '#222', step: true},
        {data: tr.platform, color: '#1f77b4', step: true, w: 1.6}],
        markers: bus.events, h: 130});
    }
    app.append(div);
  }
}
</script>
</body>
</html>
"""


def render(path, scenarios, sections):
    event_kinds = {k: v[1] for k, v in EVENT_STYLE.items()}
    data = {'scenarios': scenarios, 'sections': sections}
    html = HTML.replace('__DATA__', json.dumps(data)) \
               .replace('__EVENT_KINDS__', json.dumps(event_kinds, ensure_ascii=False))
    with open(path, 'w', encoding='utf-8') as f:
        f.write(html)
