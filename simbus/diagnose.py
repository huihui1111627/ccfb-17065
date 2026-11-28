"""任务4: 只看网关侧日志, 判断哪条总线、哪台设备拖累了整条总线。

网关能看到的: 每次读写的耗时与成败、COV 到达、续期是否迟/失败、
订阅失效、令牌周期、令牌重建、自己传令牌时的超时、PFM 发现/探测失败。
看不到设备之间的令牌传递细节 —— 诊断只能靠这些间接证据。
"""
from __future__ import annotations

from collections import Counter, defaultdict


def diagnose(log_entries):
    """log_entries: model.Bus.emit 产生的 dict 列表(可含多条总线)。

    返回 {bus_name: {'metrics': {...}, 'verdicts': [str, ...]}}, 按问题严重度排序。
    """
    by_bus = defaultdict(list)
    for e in log_entries:
        by_bus[e['bus']].append(e)

    report = {}
    for bus, evs in by_bus.items():
        m = {}
        verdicts = []

        rots = [e['dur'] for e in evs if e['op'] == 'rotation']
        if rots:
            rots_sorted = sorted(rots)
            m['rot_median'] = round(rots_sorted[len(rots) // 2], 3)
            m['rot_p95'] = round(rots_sorted[int(len(rots) * 0.95)], 3)
            m['rot_max'] = round(max(rots), 3)

        reinits = [e for e in evs if e['op'] == 'reinit_start']
        m['reinit_count'] = len(reinits)
        reinit_durs = [e['dur'] for e in evs if e['op'] == 'reinit_done' and e['dur']]
        if reinit_durs:
            m['reinit_avg_s'] = round(sum(reinit_durs) / len(reinit_durs), 3)

        token_timeouts = Counter(e['addr'] for e in evs if e['op'] == 'token_timeout')
        joins = Counter(e['addr'] for e in evs if e['op'] == 'join')
        drops = Counter(e['addr'] for e in evs if e['op'] == 'drop')
        crashes = Counter(e['addr'] for e in evs if e['op'] == 'crash')
        read_fail = Counter(e['addr'] for e in evs
                            if e['op'] == 'read' and not e['ok'])
        read_fail_kind = defaultdict(Counter)
        for e in evs:
            if e['op'] == 'read' and not e['ok']:
                read_fail_kind[e['addr']][e['detail']] += 1
        garbled = Counter(e['addr'] for e in evs if e['op'] == 'pfm_garbled')
        lapses = Counter(e['addr'] for e in evs if e['op'] == 'sub_lapse')
        renew_late = Counter(e['addr'] for e in evs
                             if e['op'] == 'renew' and e['detail'])
        offlines = Counter(e['addr'] for e in evs if e['op'] == 'offline')

        # --- 判定 ---
        if len(reinits) >= 3:
            # 令牌反复重建: 找重建前后反复入环/崩溃的设备
            flappers = [a for a in set(joins) | set(crashes)
                        if joins[a] + crashes[a] >= 3 or crashes[a] >= 2]
            flappers.sort(key=lambda a: -(crashes[a] + joins[a]))
            if flappers:
                verdicts.append(
                    f'令牌反复重建 {len(reinits)} 次; 设备地址 {flappers[0]} '
                    f'反复掉线/重启(崩溃 {crashes[flappers[0]]} 次, 重新入环 '
                    f'{joins[flappers[0]]} 次) —— 它持令牌时掉线导致整线等令牌重建, '
                    f'是拖累本条总线的主因')
            else:
                verdicts.append(f'令牌反复重建 {len(reinits)} 次, 但未定位到具体设备')

        for addr, n in token_timeouts.most_common(3):
            if n >= 2:
                verdicts.append(f'传令牌给地址 {addr} 超时 {n} 次, 已将其剔除出环 '
                                f'(设备掉线或未响应)')

        for addr, kinds in read_fail_kind.items():
            if kinds.get('conflict', 0) >= 1 or garbled.get(addr, 0) >= 1:
                verdicts.append(f'地址 {addr} 应答混乱(读超时 detail=conflict, '
                                f'探测应答花帧 {garbled[addr]} 次) —— 疑似地址冲突, '
                                f'该地址所有点位无法更新')
            elif sum(kinds.values()) >= 3:
                verdicts.append(f'地址 {addr} 读取连续超时 {sum(kinds.values())} 次 '
                                f'(设备离线)')

        for addr, n in lapses.items():
            verdicts.append(f'地址 {addr} 的 COV 订阅失效 {n} 次(续期没排上/没应答), '
                            f'平台只能看到旧值')
        for addr, n in renew_late.most_common(3):
            if n >= 2:
                verdicts.append(f'地址 {addr} 续期迟到 {n} 次 —— 网关帧预算被挤占')

        # 严重度评分, 用于跨总线排序
        score = (len(reinits) * 10 + sum(token_timeouts.values()) * 3
                 + sum(read_fail.values()) * 2 + sum(lapses.values()) * 5)
        report[bus] = {'metrics': m, 'verdicts': verdicts, 'score': score,
                       'token_timeouts': dict(token_timeouts),
                       'read_fail': dict(read_fail)}

    return dict(sorted(report.items(), key=lambda kv: -kv[1]['score']))
