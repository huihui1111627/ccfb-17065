"""场景生成: 几栋楼、几条总线、几十到上百台设备、几档波特率、昼夜负载。

三个场景:
- sc1 基线(任务1): 无故障, 验证令牌周期/点位延迟的推演 vs 仿真。
- sc2 故障(任务2/4): 反复重启、掉线、地址冲突, 然后恢复。
- sc3 优化(任务3): 用 optimize.plan_bus 生成的配置跑, 验证关键点位延迟。
"""
from __future__ import annotations

from .model import Sim, Bus, Device

# 点位类型: (白天变化率/s, 夜间变化率/s, 允许最大延迟s)
KINDS = {
    'temp':  dict(rate_day=1 / 90,  rate_night=1 / 240, max_latency=30),
    'humid': dict(rate_day=1 / 150, rate_night=1 / 400, max_latency=120),
    'co2':   dict(rate_day=1 / 60,  rate_night=1 / 180, max_latency=60),
    'fan':   dict(rate_day=1 / 200, rate_night=1 / 600, max_latency=20),
    'valve': dict(rate_day=1 / 120, rate_night=1 / 300, max_latency=20),
    'light': dict(rate_day=1 / 240, rate_night=1 / 90,  max_latency=10),
}

# 设备类型 -> 点位组成
DEV_TYPES = {
    'AHU':   ['temp', 'humid', 'fan', 'valve'],          # 空调箱
    'FAU':   ['temp', 'fan', 'co2', 'humid'],            # 新风机
    'VAV':   ['temp', 'valve', 'co2'],                   # 变风量末端
    'LIGHT': ['light', 'light', 'light'],                # 照明控制器
}

COV_KINDS = {'temp', 'humid', 'co2', 'fan', 'light'}  # 默认配置: 大部分靠订阅
POLL_KINDS = {'valve'}      # 阀门反馈等关键量轮询保底
DEFAULT_POLL_INTERVAL = 20.0


def make_device(bus, addr, dtype, rng):
    dev = Device(bus, addr, f'{dtype}-{addr}')
    for i, kind in enumerate(DEV_TYPES[dtype]):
        k = KINDS[kind]
        from .model import Point
        pt = Point(dev, f'{kind}{i}', kind, k['rate_day'], k['rate_night'],
                   k['max_latency'])
        if kind in COV_KINDS:
            pt.mode = 'cov'
        else:
            pt.mode = 'poll'
            pt.poll_interval = DEFAULT_POLL_INTERVAL
        dev.points.append(pt)
    return dev


def build_bus(sim, platform, name, building, baud, n_devices, rng,
              phases, t_renew=30.0):
    bus = Bus(sim, name, building, baud, platform, t_renew=t_renew)
    bus.phases = phases
    types = list(DEV_TYPES)
    for i in range(1, n_devices + 1):
        dtype = types[i % len(types)]
        bus.add_device(make_device(bus, i, dtype, rng))
    return bus


def scenario_1(seed=11):
    """基线: 三栋楼四条总线, 无故障。"""
    sim = Sim(seed)
    rng = sim.rng
    platform = {}
    phases = [(0, 'day'), (100, 'night')]
    buses = [
        build_bus(sim, platform, 'A-1F', 'A座', 38400, 30, rng, phases),
        build_bus(sim, platform, 'A-2F', 'A座', 9600, 60, rng, phases),
        build_bus(sim, platform, 'B-1F', 'B座', 76800, 100, rng, phases),
        build_bus(sim, platform, 'C-1F', 'C座', 19200, 25, rng, phases),
    ]
    for bus in buses:
        # 每条总线挑几个点做轨迹跟踪
        pts = list(bus.all_points())
        for pt in pts[:2] + pts[len(pts) // 2:len(pts) // 2 + 2]:
            bus.trace_point(pt)
    return sim, buses, 200.0


def scenario_2(seed=22):
    """故障场景: A-2F(9600 波特, 60 台)上
    - 17 号设备 t=40~100 反复重启(持令牌时高概率崩溃)
    - 23 号设备 t=60~120 掉线
    - t=70 新装设备误设成 31 号(与现有 31 冲突), t=130 改到 87
    t=140 后全部恢复, 跑到 220s 验证平台值与设备值一致。
    """
    sim = Sim(seed)
    rng = sim.rng
    platform = {}
    phases = [(0, 'day'), (110, 'night')]
    buses = [
        build_bus(sim, platform, 'A-1F', 'A座', 38400, 30, rng, phases),
        build_bus(sim, platform, 'A-2F', 'A座', 9600, 60, rng, phases),
        build_bus(sim, platform, 'B-1F', 'B座', 76800, 100, rng, phases),
    ]
    bus = buses[1]
    flapper = bus.devices[17][0]
    dead = bus.devices[23][0]
    conflict_old = bus.devices[31][0]

    # 反复重启: 40~100s, 每 ~4s 一次, 且持令牌时 60% 概率崩溃
    t = 40.0
    while t < 100.0:
        sim.sched(t, bus.set_online, flapper, False, 'reboot')
        sim.sched(t + 1.5, bus.set_online, flapper, True, 'reboot')
        t += 4.0
    sim.sched(40.0, lambda: setattr(flapper, 'crash_on_token', 0.6))
    sim.sched(100.0, lambda: setattr(flapper, 'crash_on_token', 0.0))
    sim.sched(101.0, bus.set_online, flapper, True, 'reboot')  # 故障期结束, 确保回在线

    # 掉线
    sim.sched(60.0, bus.set_online, dead, False, 'power')
    sim.sched(120.0, bus.set_online, dead, True, 'power')

    # 地址冲突: t=70 出现第二个 31 号, t=130 挪到 87
    intruder = make_device(bus, 31, 'VAV', rng)
    intruder.discovered = False
    def add_intruder():
        bus.devices.setdefault(31, []).append(intruder)
        for pt in intruder.points:           # 中途上线的设备也要排点位变化
            pt.value = round(rng.uniform(0, 1), 4)
            bus._sched_change(pt)
        bus.emit(sim.t, 'conflict_start', addr=31)
    sim.sched(70.0, add_intruder)
    sim.sched(130.0, bus.move_addr, intruder, 87)

    for b in buses:
        pts = list(b.all_points())
        for pt in pts[:2]:
            b.trace_point(pt)
    for pt in flapper.points[:2] + dead.points[:2] + conflict_old.points[:2]:
        bus.trace_point(pt)
    return sim, buses, 280.0


def scenario_3(seed=33):
    """优化场景: B-1F(76800, 100 台)用 plan_bus 生成的配置, 昼夜两段负载。"""
    from .optimize import plan_bus
    sim = Sim(seed)
    rng = sim.rng
    platform = {}
    phases = [(0, 'day'), (75, 'night')]
    bus = build_bus(sim, platform, 'B-1F', 'B座', 76800, 100, rng, phases,
                    t_renew=45.0)
    specs = [(pt.pid, pt.device.addr, pt.rate_day, pt.max_latency)
             for pt in bus.all_points()]
    n_masters = len(bus.ring)
    assignment, stats = plan_bus(specs, bus.timing.baud, n_masters,
                                 t_renew=bus.t_renew)
    for pt in bus.all_points():
        mode, interval = assignment[pt.pid]
        pt.mode = mode
        pt.poll_interval = interval
    pts = list(bus.all_points())
    for pt in pts[:2] + pts[len(pts) // 2:len(pts) // 2 + 2]:
        bus.trace_point(pt)
    return sim, [bus], 150.0, stats
