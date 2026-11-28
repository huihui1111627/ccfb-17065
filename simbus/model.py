"""帧级令牌总线仿真核心(类 MS/TP)。

模型约定:
- 总线共享,同一时刻只有一帧在传;帧耗时 = 字节数 * 10 / 波特率 (8N1)。
- 主站(现场控制器 + 网关)按地址序传令牌;持令牌者可发若干数据帧,然后传令牌。
- 令牌传给无响应地址:等应答超时、重试 token_retries 次,然后把它从环里剔除,
  继续找下一个在线地址。
- 持令牌者掉线 => 令牌丢失 => 总线静默 no_token 后由最小编址的在线主站重建令牌。
- 新设备上线后不在环里,等网关 PFM(探测轮询)发现后才入环。
- 地址冲突:同一地址有两台设备,任何发往该地址的帧都收到"花"的应答,
  视为超时;该地址永远入不了环。
- 网关是总线上的一个主站:持令牌时按预算处理 续期 > 全量同步 > 轮询;
  设备持令牌时发 COV 通知(确认帧由网关立即回)。
"""
from __future__ import annotations

import heapq
import random
from collections import deque

BITS_PER_BYTE = 10          # 8N1: 起始位+8数据+停止位
MAX_INFO_FRAMES = 5         # 网关每次持令牌最多发几帧
MAX_COV_FRAMES = 2          # 设备每次持令牌最多发几个 COV
COV_QUEUE_LEN = 16          # 设备侧 COV 缓冲(按点位去重,大于单机点位数则不会溢出)
PFM_EVERY = 1               # 网关每持几次令牌做一次探测轮询
RENEW_SLACK = 1.5           # 超过 t_renew * RENEW_SLACK 没续期 => 订阅失效
SAMPLE_DT = 0.5             # 报表采样间隔(秒)


class Timing:
    """由波特率推出所有帧/超时时长。"""

    def __init__(self, baud: int):
        self.baud = baud
        bt = BITS_PER_BYTE / float(baud)
        self.byte = bt
        self.turnaround = 4 * bt                 # 帧间间隔/转向
        self.token = 8 * bt + self.turnaround    # 令牌帧
        self.pfm = 10 * bt + self.turnaround     # 探测轮询帧
        self.poll_req = 12 * bt + self.turnaround
        self.poll_resp_base = 10 * bt
        self.poll_resp_per_point = 6 * bt
        self.cov = 26 * bt + self.turnaround
        self.ack = 6 * bt + self.turnaround
        self.renew = 14 * bt + self.turnaround
        self.reply_timeout = 30 * bt + 0.002     # 等应答超时
        self.no_token = 0.25                     # 总线静默多久后重建令牌
        self.token_retries = 2                   # 传令牌无应答的重试次数


class Sim:
    """极简离散事件引擎。"""

    def __init__(self, seed: int = 1):
        self.t = 0.0
        self.pq = []
        self.seq = 0
        self.rng = random.Random(seed)

    def sched(self, t, fn, *args):
        self.seq += 1
        heapq.heappush(self.pq, (t, self.seq, fn, args))

    def run(self, until):
        while self.pq:
            t, _, fn, args = self.pq[0]
            if t > until:
                break
            heapq.heappop(self.pq)
            self.t = t
            fn(*args)
        self.t = until


class Point:
    _ids = 0

    def __init__(self, device, name, kind, rate_day, rate_night, max_latency):
        Point._ids += 1
        self.pid = Point._ids
        self.device = device
        self.name = name
        self.kind = kind
        self.rate_day = rate_day      # 白天平均变化率(次/秒)
        self.rate_night = rate_night  # 夜间
        self.max_latency = max_latency  # 业务允许的最大延迟(秒), 关键度
        self.value = 0.0
        self.last_change = 0.0
        self.last_update = -1.0        # 平台侧最后一次反映该点当前值的时刻
        self.mode = None               # 'cov' | 'poll'
        self.poll_interval = None
        self.lost = 0                  # 丢失的变化次数(重启清缓冲)
        self.latencies = []            # (t, 变化->平台更新的延迟)

    def rate(self, phase):
        return self.rate_day if phase == 'day' else self.rate_night


class Device:
    def __init__(self, bus, addr, name):
        self.bus = bus
        self.addr = addr
        self.name = name
        self.points = []
        self.online = True
        self.discovered = True        # 是否在令牌环里
        self.cov_queue = deque()      # (point, value, t_change)
        self.crash_on_token = 0.0     # >0: 持令牌时以该概率崩溃(反复重启的故障机)

    def __repr__(self):
        return f'<Dev {self.name}@{self.addr}>'


class Gateway:
    """总线上的主站:轮询、COV 订阅、续期、上线全量同步。"""

    def __init__(self, bus, addr=0):
        self.bus = bus
        self.addr = addr
        self.online = True
        self.discovered = True
        self.poll_points = []          # 轮询点位
        self.next_poll = {}            # pid -> 下次轮询时刻
        self.sub_devices = []          # 有订阅点位的设备地址
        self.next_renew = {}           # dev addr -> 应续期时刻
        self.last_renew_ok = {}        # dev addr -> 实际续期成功时刻
        self.resync_queue = deque()    # 待全量同步的设备地址
        self.lapsed = set()            # 订阅已失效的设备地址


class Bus:
    def __init__(self, sim, name, building, baud, platform, t_renew=30.0):
        self.sim = sim
        self.name = name
        self.building = building
        self.timing = Timing(baud)
        self.platform = platform       # dict pid -> (value, t)
        self.t_renew = t_renew
        self.devices = {}              # addr -> [Device, ...] (>1 即地址冲突)
        self.known_addrs = set()       # 网关配置过的设备地址
        self.gateway = Gateway(self)
        self.devices[0] = [self.gateway]
        self.ring = [0]                # 令牌环(地址升序)
        self.max_addr = 0
        self.current = None            # 当前持令牌地址, None=令牌丢失中
        self.gen = 0                   # 令牌代数, 用于作废过期事件
        self.last_gw_token = None
        self.pfm_cursor = 1
        self.pfm_known_idx = 0
        self.rot_since_pfm = 0
        self.phases = [(0.0, 'day')]   # 负载阶段
        self.quiet_after = None        # 设了之后, 该时刻起点位不再变化(静默收尾)
        # 日志与统计
        self.log = []                  # 网关可观测日志(任务4的输入)
        self.rotations = []            # (t, 令牌周期)
        self.reinits = []              # [t_lost, t_recovered]
        self.token_series = []         # (t, holder_addr|-1)
        self.wrong_series = []         # (t, 平台值!=真实值 的点位数)
        self.traced = {}               # pid -> {'actual':[], 'platform':[]}

    # ---------- 基础查询 ----------
    def phase(self, t=None):
        t = self.sim.t if t is None else t
        ph = self.phases[0][1]
        for ts, p in self.phases:
            if t >= ts:
                ph = p
        return ph

    def addr_status(self, addr):
        devs = self.devices.get(addr, [])
        if not devs:
            return 'empty'
        if len(devs) > 1:
            return 'conflict'
        d = devs[0]
        return 'online' if d.online else 'offline'

    def addr_online(self, addr):
        return self.addr_status(addr) == 'online'

    def master(self, addr):
        devs = self.devices.get(addr)
        if not devs or len(devs) > 1:
            return None
        return devs[0]

    def all_points(self):
        for devs in self.devices.values():
            if len(devs) == 1 and isinstance(devs[0], Device):
                yield from devs[0].points

    def emit(self, t, op, addr=None, point=None, dur=None, ok=True, detail=''):
        self.log.append(dict(t=round(t, 4), bus=self.name, op=op, addr=addr,
                             point=point, dur=None if dur is None else round(dur, 4),
                             ok=ok, detail=detail))

    # ---------- 组网 ----------
    def add_device(self, dev):
        self.devices.setdefault(dev.addr, []).append(dev)
        self.known_addrs.add(dev.addr)
        self.max_addr = max(self.max_addr, dev.addr)
        if dev.discovered and self.addr_status(dev.addr) == 'online':
            self.ring.append(dev.addr)
            self.ring.sort()

    def start(self):
        # 点位变化调度
        for pt in self.all_points():
            pt.value = round(self.sim.rng.uniform(0, 1), 4)
            self._sched_change(pt)
            if pt.mode == 'poll':
                gw = self.gateway
                gw.poll_points.append(pt)
                gw.next_poll[pt.pid] = self.sim.rng.uniform(0, pt.poll_interval)
        gw = self.gateway
        subs = {}
        for pt in self.all_points():
            if pt.mode == 'cov':
                subs.setdefault(pt.device.addr, 0)
        gw.sub_devices = sorted(subs)
        for i, a in enumerate(gw.sub_devices):
            gw.next_renew[a] = i * self.t_renew / max(1, len(gw.sub_devices))
            gw.last_renew_ok[a] = 0.0
        # 开局全量同步
        for addr, devs in sorted(self.devices.items()):
            if addr != 0 and len(devs) == 1 and devs[0].discovered:
                gw.resync_queue.append(addr)
        # 启动令牌
        self.sim.sched(0.0, self.token_arrive, self.ring[0], self.gen)
        # 订阅失效巡检
        self.sim.sched(1.0, self._lapse_check)
        # 报表采样
        self.sim.sched(SAMPLE_DT, self._sample)

    def _sched_change(self, pt):
        if self.quiet_after is not None and self.sim.t >= self.quiet_after:
            return
        r = pt.rate(self.phase())
        if r <= 0:
            return
        dt = self.sim.rng.expovariate(r)
        self.sim.sched(self.sim.t + dt, self._point_change, pt)

    def _point_change(self, pt):
        t = self.sim.t
        if self.quiet_after is not None and t >= self.quiet_after:
            return                      # 静默收尾期: 不再产生新变化
        dev = pt.device
        rng = self.sim.rng
        v = round(rng.uniform(0, 1), 4)
        while v == pt.value:
            v = round(rng.uniform(0, 1), 4)
        pt.value = v
        pt.last_change = t
        self._trace(pt, 'actual', t, v)
        if not dev.online:
            # 设备离线期间的变化: 平台看不到, 等重新入环全量同步补回;
            # 中间变化过程对平台来说丢了
            pt.lost += 1
        elif pt.mode == 'cov':
            # 按点位去重入队(设备侧 COV 缓冲)
            for i, (qpt, _, _) in enumerate(dev.cov_queue):
                if qpt is pt:
                    del dev.cov_queue[i]
                    break
            if len(dev.cov_queue) >= COV_QUEUE_LEN:
                old = dev.cov_queue.popleft()
                old[0].lost += 1
            dev.cov_queue.append((pt, v, t))
        self._sched_change(pt)

    # ---------- 令牌机制 ----------
    def token_arrive(self, addr, gen):
        if gen != self.gen:
            return
        t = self.sim.t
        if not self.addr_online(addr):
            self.token_lost(t)
            return
        holder = self.master(addr)
        # 故障机:持令牌时崩溃 => 令牌丢失
        if isinstance(holder, Device) and holder.crash_on_token > 0 \
                and self.sim.rng.random() < holder.crash_on_token:
            self.emit(t, 'crash', addr=addr)
            for qpt, _, _ in holder.cov_queue:   # 崩溃重启: COV 缓冲丢失
                qpt.lost += 1
            holder.cov_queue.clear()
            self._drop_from_ring(holder)
            holder.online = False
            self.token_lost(t)
            return
        self.current = addr
        t_end = t
        if addr == self.gateway.addr:
            if self.last_gw_token is not None:
                rot = t - self.last_gw_token
                self.rotations.append((t, rot))
                self.emit(t, 'rotation', dur=rot)
            self.last_gw_token = t
            t_end += self._gateway_work(t)
            self.rot_since_pfm += 1
            if self.rot_since_pfm >= PFM_EVERY:
                self.rot_since_pfm = 0
                t_end += self._do_pfm(t_end)
        else:
            t_end += self._device_work(holder, t)
        nxt, cost = self._pass_token(addr)
        t_end += cost
        self.sim.sched(t_end, self.token_arrive, nxt, self.gen)

    def _successor(self, addr):
        for a in self.ring:
            if a > addr:
                return a
        return self.ring[0]

    def _pass_token(self, addr):
        tm = self.timing
        cost = 0.0
        nxt = self._successor(addr)
        while True:
            cost += tm.token
            if self.addr_online(nxt):
                return nxt, cost
            st = self.addr_status(nxt)
            for _ in range(tm.token_retries):
                cost += tm.reply_timeout + tm.token
            self.emit(self.sim.t, 'token_timeout', addr=nxt, detail=st)
            self._drop_from_ring(self.devices[nxt][0])
            self.emit(self.sim.t, 'drop', addr=nxt, detail=st)
            nxt = self._successor(addr)

    def _drop_from_ring(self, dev):
        if dev.addr in self.ring:
            self.ring.remove(dev.addr)
        dev.discovered = False

    def token_lost(self, t):
        self.gen += 1
        self.current = None
        self.reinits.append([t, None])
        self.emit(t, 'reinit_start')
        self.sim.sched(t + self.timing.no_token, self._regen, self.gen)

    def _regen(self, gen):
        if gen != self.gen:
            return
        t = self.sim.t
        cands = [a for a in self.ring if self.addr_online(a)]
        if not cands:
            self.sim.sched(t + 0.1, self._regen, gen)
            return
        addr = min(cands)
        self.reinits[-1][1] = t
        self.emit(t, 'reinit_done', dur=t - self.reinits[-1][0])
        self.sim.sched(t + self.timing.token, self.token_arrive, addr, gen)

    # ---------- 设备上下线 / 冲突 ----------
    def set_online(self, dev, flag, reason=''):
        t = self.sim.t
        if dev.online == flag:
            return
        dev.online = flag
        self.emit(t, 'online' if flag else 'offline', addr=dev.addr, detail=reason)
        if not flag:
            lost = len(dev.cov_queue)
            for qpt, _, _ in dev.cov_queue:
                qpt.lost += 1
            dev.cov_queue.clear()     # 重启/掉电:COV 缓冲丢失
            if dev.addr in self.ring and self.current == dev.addr:
                self._drop_from_ring(dev)
                self.token_lost(t)    # 持令牌时掉线 => 令牌丢失
            # 非持令牌掉线:留在环里,等传令牌超时后剔除
        # 上线:不入环,等 PFM 发现

    def move_addr(self, dev, new_addr):
        """修地址冲突:把设备挪到空闲地址。"""
        t = self.sim.t
        self.devices[dev.addr].remove(dev)
        if not self.devices[dev.addr]:
            del self.devices[dev.addr]
        dev.addr = new_addr
        dev.discovered = False
        self.devices.setdefault(new_addr, []).append(dev)
        self.max_addr = max(self.max_addr, new_addr)
        self.emit(t, 'addr_moved', addr=new_addr)

    # ---------- 数据帧 ----------
    def _device_work(self, dev, t):
        tm = self.timing
        dur = 0.0
        n = min(len(dev.cov_queue), MAX_COV_FRAMES)
        for _ in range(n):
            pt, val, tc = dev.cov_queue.popleft()
            dur += tm.cov + tm.ack
            self._platform_update(pt, val, t + dur, 'cov')
        return dur

    def _gateway_work(self, t):
        gw = self.gateway
        tm = self.timing
        dur = 0.0
        budget = MAX_INFO_FRAMES
        # 1. 订阅续期
        for addr in sorted(gw.sub_devices, key=lambda a: gw.next_renew[a]):
            if budget <= 0 or gw.next_renew[addr] > t:
                continue
            frame = tm.renew + tm.ack
            dur += frame
            budget -= 1
            late = t - gw.next_renew[addr]
            gw.next_renew[addr] = t + self.t_renew
            ok = self.addr_online(addr)
            if ok:
                gw.last_renew_ok[addr] = t
                if addr in gw.lapsed:
                    gw.lapsed.discard(addr)
                    self.emit(t, 'sub_recovered', addr=addr)
            self.emit(t, 'renew', addr=addr, dur=frame, ok=ok,
                      detail=f'late={late:.1f}s' if late > 0.2 * self.t_renew else '')
        # 2. 上线全量同步(帧预算允许的话一次同步多台)
        while budget > 0 and gw.resync_queue:
            addr = gw.resync_queue.popleft()
            dev = self.master(addr)
            if dev is not None and self.addr_online(addr):
                n = len(dev.points)
                frame = tm.poll_req + tm.poll_resp_base + tm.poll_resp_per_point * n
                dur += frame
                for pt in dev.points:
                    self._platform_update(pt, pt.value, t + dur, 'resync')
                self.emit(t, 'resync', addr=addr, dur=frame, ok=True)
            else:
                dur += tm.poll_req + tm.reply_timeout
                self.emit(t, 'resync', addr=addr, ok=False,
                          detail=self.addr_status(addr))
            budget -= 1
        # 3. 轮询
        for pt in gw.poll_points:
            if budget <= 0:
                break
            if gw.next_poll[pt.pid] > t:
                continue
            frame = tm.poll_req
            st = self.addr_status(pt.device.addr)
            if st == 'online':
                frame += tm.poll_resp_base + tm.poll_resp_per_point
                self._platform_update(pt, pt.value, t + dur + frame, 'poll')
                self.emit(t, 'read', addr=pt.device.addr, point=pt.pid,
                          dur=frame, ok=True)
            else:
                frame += tm.reply_timeout
                self.emit(t, 'read', addr=pt.device.addr, point=pt.pid,
                          dur=frame, ok=False, detail=st)
            dur += frame
            budget -= 1
            gw.next_poll[pt.pid] = t + pt.poll_interval
        return dur

    def _do_pfm(self, t):
        tm = self.timing
        # 优先探测"配置过但不在环里"的地址(轮转, 避免被某个死地址卡住)
        missing = [a for a in sorted(self.known_addrs)
                   if a not in self.ring and a != self.gateway.addr
                   and self.addr_status(a) != 'empty']
        if missing:
            a = missing[self.pfm_known_idx % len(missing)]
            self.pfm_known_idx += 1
            return self._pfm_probe(a, t)
        # 其次轮扫地址空间, 发现未配置过的设备(如新装/改地址的)
        if self.max_addr < 1:
            return 0.0
        for _ in range(self.max_addr + 1):
            a = self.pfm_cursor
            self.pfm_cursor += 1
            if self.pfm_cursor > self.max_addr:
                self.pfm_cursor = 1
            if a in self.ring or a == self.gateway.addr:
                continue
            return self._pfm_probe(a, t)
        return 0.0

    def _pfm_probe(self, a, t):
        tm = self.timing
        st = self.addr_status(a)
        if st == 'online':
            self.ring.append(a)
            self.ring.sort()
            dev = self.master(a)
            dev.discovered = True
            self.emit(t, 'join', addr=a)
            self.gateway.resync_queue.append(a)   # 重新上线 => 全量同步
            return tm.pfm + tm.ack
        if st == 'conflict':
            self.emit(t, 'pfm_garbled', addr=a)
            return tm.pfm + tm.reply_timeout
        return tm.pfm + tm.reply_timeout          # 空地址/离线

    # ---------- 平台侧 ----------
    def _platform_update(self, pt, val, t, how):
        self.platform[pt.pid] = (val, t)
        if pt.last_change > pt.last_update:
            lat = t - pt.last_change
            pt.latencies.append((t, lat))
            pt.last_update = t
        else:
            pt.last_update = t
        self._trace(pt, 'platform', t, val)
        if how == 'cov':
            self.emit(t, 'cov', addr=pt.device.addr, point=pt.pid,
                      dur=t - pt.last_change)

    def _lapse_check(self):
        t = self.sim.t
        gw = self.gateway
        for addr in gw.sub_devices:
            if addr in gw.lapsed:
                continue
            if t - gw.last_renew_ok.get(addr, 0.0) > RENEW_SLACK * self.t_renew:
                gw.lapsed.add(addr)
                self.emit(t, 'sub_lapse', addr=addr,
                          detail=f'>{RENEW_SLACK}x t_renew 未续期')
        self.sim.sched(t + 1.0, self._lapse_check)

    # ---------- 报表采样 ----------
    def trace_point(self, pt):
        self.traced[pt.pid] = {'name': f'{pt.device.name}/{pt.name}',
                               'actual': [], 'platform': []}

    def _trace(self, pt, which, t, v):
        tr = self.traced.get(pt.pid)
        if tr is not None:
            tr[which].append((round(t, 2), v))

    def _sample(self):
        t = self.sim.t
        self.token_series.append((round(t, 2),
                                  self.current if self.current is not None else -1))
        wrong = 0
        for pt in self.all_points():
            pv = self.platform.get(pt.pid)
            if pv is None or pv[0] != pt.value:
                wrong += 1
        self.wrong_series.append((round(t, 2), wrong))
        self.sim.sched(t + SAMPLE_DT, self._sample)
