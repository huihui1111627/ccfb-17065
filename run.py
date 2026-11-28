#!/usr/bin/env python3
"""跑全部场景, 输出四个任务的推演/仿真对账, 生成 HTML 报告。

用法: python3 run.py [输出目录]
"""
import os
import statistics
import sys

from simbus import scenarios
from simbus.analytics import (predict_rotation, predict_max_latency,
                              predict_reinit, predict_drop_cost)
from simbus.diagnose import diagnose
from simbus.report import collect_bus, render


def median(xs):
    return statistics.median(xs) if xs else 0.0


def max_lat(points, mode, t_lo=0.0, t_hi=1e18):
    lats = [l for p in points if p.mode == mode
            for (t, l) in p.latencies if t_lo <= t <= t_hi]
    return max(lats) if lats else 0.0


def consistency(buses, platform):
    """恢复后平台值应与设备实际值一致(在线且已入环、无冲突的设备)。"""
    rows = []
    for bus in buses:
        total = bad = excluded = 0
        for pt in bus.all_points():
            st = bus.addr_status(pt.device.addr)
            if st != 'online' or not pt.device.discovered:
                excluded += 1
                continue
            total += 1
            pv = platform.get(pt.pid)
            if pv is None or pv[0] != pt.value:
                bad += 1
        rows.append((bus.name, total, bad, excluded))
    return rows


def main():
    outdir = sys.argv[1] if len(sys.argv) > 1 else 'results'
    os.makedirs(outdir, exist_ok=True)
    report_scenarios = []
    sections = []

    # ============ 场景1: 基线(任务1) ============
    print('=' * 72)
    print('场景1 基线运行中 ...')
    sim, buses, dur = scenarios.scenario_1()
    for b in buses:
        b.quiet_after = dur - 30
        b.start()
    sim.run(dur)
    platform = sim_platform = buses[0].platform

    rows1 = []
    W0, W1 = 30.0, 95.0     # 白天稳态统计窗口(避开开局全量同步)
    print(f'\n【任务1】令牌周期与点位最大延迟: 推演 vs 逐帧仿真 '
          f'(白天稳态 {W0:.0f}~{W1:.0f}s)')
    hdr = f'{"总线":<8}{"波特":>7}{"主站":>5}{"令牌圈推演":>11}{"令牌圈实测":>11}' \
          f'{"轮询点延迟推演":>14}{"实测":>8}{"COV延迟推演":>12}{"实测":>8}'
    print(hdr)
    for bus in buses:
        pts = list(bus.all_points())
        n_masters = len(bus.ring)
        est = predict_max_latency(bus.timing.baud, n_masters, pts, bus.t_renew)
        rots = [r for (t, r) in bus.rotations if W0 <= t <= W1]
        rot_med = median(rots)
        poll_meas = max_lat(pts, 'poll', W0, W1)
        cov_meas = max_lat(pts, 'cov', W0, W1)
        poll_pred = est['poll']['max_latency'] if est['poll'] else 0
        cov_pred = est['cov']['max_latency'] if est['cov'] else 0
        print(f'{bus.name:<8}{bus.timing.baud:>7}{n_masters:>5}'
              f'{est["T_rot"]:>10.2f}s{rot_med:>10.2f}s'
              f'{poll_pred:>13.1f}s{poll_meas:>7.1f}s'
              f'{cov_pred:>11.2f}s{cov_meas:>7.1f}s')
        rows1.append([bus.name, bus.timing.baud, n_masters,
                      f"{est['T_rot']:.2f}s", f'{rot_med:.2f}s',
                      f'{poll_pred:.1f}s', f'{poll_meas:.1f}s',
                      f'{cov_pred:.2f}s', f'{cov_meas:.1f}s'])
    sections.append({'title': '任务1: 令牌周期与点位最大延迟(推演 vs 仿真)',
                     'table': {'headers': ['总线', '波特率', '主站数',
                                           '令牌圈(推演)', '令牌圈(实测)',
                                           '轮询点最大延迟(推演)', '轮询点最大延迟(实测)',
                                           'COV点最大延迟(推演)', 'COV点最大延迟(实测)'],
                               'rows': rows1}})
    cons1 = consistency(buses, platform)
    report_scenarios.append({'title': '场景1 基线(无故障)',
                             'buses': [collect_bus(b) for b in buses]})

    # ============ 场景2: 故障(任务2/4) ============
    print('\n' + '=' * 72)
    print('场景2 故障运行中(反复重启/掉线/地址冲突) ...')
    sim2, buses2, dur2 = scenarios.scenario_2()
    for b in buses2:
        b.quiet_after = dur2 - 30
        b.start()
    sim2.run(dur2)
    platform2 = buses2[0].platform

    print(f'\n【任务2】令牌重建与变化丢失 (以 A-2F/9600 为例)')
    bus = buses2[1]
    tm = bus.timing
    reinit_pred = predict_reinit(tm.baud)
    drop_pred = predict_drop_cost(tm.baud)
    reinit_meas = [r[1] - r[0] for r in bus.reinits if r[1] is not None]
    print(f'  令牌重建耗时: 推演 {reinit_pred*1000:.0f}ms, '
          f'实测平均 {median(reinit_meas)*1000:.0f}ms, 共 {len(bus.reinits)} 次')
    print(f'  剔除无响应地址代价: 推演 {drop_pred*1000:.0f}ms/次, '
          f'实测传令牌超时 {sum(1 for e in bus.log if e["op"]=="token_timeout")} 次')
    pts = list(bus.all_points())
    lost = sum(p.lost for p in pts)
    delayed = sum(1 for p in pts for (t, l) in p.latencies if 40 <= t <= 150)
    print(f'  故障窗口内: COV 缓冲被重启清空而丢失的变化 {lost} 次'
          f'(靠重新入环后的全量同步补回); 被延迟但最终送达的更新 {delayed} 次')
    print(f'  轮询点位: 不丢, 只是晚到(设备恢复后下一轮轮询即刷新)')
    sections.append({'title': '任务2: 故障影响(场景2, A-2F 9600波特)',
                     'table': {'headers': ['指标', '推演', '仿真实测'],
                               'rows': [
                                   ['令牌重建耗时', f'{reinit_pred*1000:.0f}ms',
                                    f'{median(reinit_meas)*1000:.0f}ms x {len(bus.reinits)}次'],
                                   ['剔除无响应地址', f'{drop_pred*1000:.0f}ms/次',
                                    f"超时{sum(1 for e in bus.log if e['op']=='token_timeout')}次"],
                                   ['COV变化丢失(重启清缓冲)', '-', f'{lost}次'],
                                   ['延迟后送达的更新', '-', f'{delayed}次'],
                               ]}})

    print(f'\n【任务4】只看网关日志的诊断结论:')
    all_logs = [e for b in buses2 for e in b.log]
    diag = diagnose(all_logs)
    diag_lines = []
    for bname, r in diag.items():
        line = f'总线 {bname} (严重度 {r["score"]}):'
        print(f'  {line}')
        diag_lines.append(line)
        for v in r['verdicts']:
            print(f'    - {v}')
            diag_lines.append('  - ' + v)
    sections.append({'title': '任务4: 网关日志诊断', 'text': '\n'.join(diag_lines)})

    cons2 = consistency(buses2, platform2)
    report_scenarios.append({'title': '场景2 故障与恢复',
                             'buses': [collect_bus(b) for b in buses2]})

    # ============ 场景3: 优化配置(任务3) ============
    print('\n' + '=' * 72)
    print('场景3 优化配置运行中 ...')
    sim3, buses3, dur3, opt_stats = scenarios.scenario_3()
    for b in buses3:
        b.quiet_after = dur3 - 30
        b.start()
    sim3.run(dur3)
    platform3 = buses3[0].platform
    bus3 = buses3[0]
    pts3 = list(bus3.all_points())

    print(f'\n【任务3】优化配置 (B-1F, 76800波特, 100台):')
    print(f'  COV订阅 {opt_stats["n_cov"]} 点, 轮询 {opt_stats["n_poll"]} 点, '
          f'续期间隔 {opt_stats["t_renew"]}s')
    print(f'  推演令牌圈 {opt_stats["T_rot_pred"]}s, '
          f'数据帧占比 {opt_stats["data_frac"]*100:.0f}%, '
          f'网关每圈帧数 {opt_stats["frames_per_rot"]}(预算5)')
    # 关键点位延迟达标检查(避开开局同步瞬态)
    crit = [p for p in pts3 if p.max_latency <= 20]
    ok = bad = 0
    for p in crit:
        lats = [l for (t, l) in p.latencies if t > 30]
        if not lats:
            continue
        p95 = sorted(lats)[int(len(lats) * 0.95)]
        if p95 <= p.max_latency:
            ok += 1
        else:
            bad += 1
    print(f'  关键点位(允许延迟<=20s) p95延迟达标: {ok} 个, 超标: {bad} 个')
    # 与默认配置对比总线时间
    default_specs_cov = sum(1 for p in pts3 if p.kind in scenarios.COV_KINDS)
    print(f'  (默认配置: COV {default_specs_cov} 点 / 轮询 {len(pts3)-default_specs_cov} 点)')
    sections.append({'title': '任务3: 最省总线时间的轮询/订阅配置(场景3)',
                     'table': {'headers': ['指标', '值'],
                               'rows': [
                                   ['COV订阅点数', opt_stats['n_cov']],
                                   ['轮询点数', opt_stats['n_poll']],
                                   ['续期间隔', f'{opt_stats["t_renew"]}s'],
                                   ['令牌圈(推演)', f'{opt_stats["T_rot_pred"]}s'],
                                   ['数据帧总线占比', f'{opt_stats["data_frac"]*100:.0f}%'],
                                   ['网关每圈帧数(预算5)', opt_stats['frames_per_rot']],
                                   ['关键点位p95达标', f'{ok}/{ok+bad}'],
                               ]}})
    cons3 = consistency(buses3, platform3)
    report_scenarios.append({'title': '场景3 优化配置',
                             'buses': [collect_bus(b) for b in buses3]})

    # ============ 一致性总结 ============
    print('\n【一致性】恢复后平台值 vs 设备实际值:')
    cons_rows = []
    all_ok = True
    for tag, cons in [('场景1', cons1), ('场景2', cons2), ('场景3', cons3)]:
        for name, total, badn, excl in cons:
            stat = 'OK 一致' if badn == 0 else f'FAIL {badn} 点不一致'
            if badn or excl:
                all_ok = False
            if excl:
                stat += f' (还有 {excl} 点未恢复)'
            print(f'  {tag} {name}: {total} 点检查, {stat}')
            cons_rows.append([tag, name, total, stat])
    sections.append({'title': '恢复后平台值与设备实际值一致性',
                     'table': {'headers': ['场景', '总线', '检查点数', '结果'],
                               'rows': cons_rows}})

    out = os.path.join(outdir, 'report.html')
    render(out, report_scenarios, sections)
    print(f'\n报告已生成: {out}')
    print('总体一致性:', '全部一致 OK' if all_ok else '存在不一致, 需检查')


if __name__ == '__main__':
    main()
