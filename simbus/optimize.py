"""任务3: 轮询/订阅(COV)分配与续期间隔优化。

原则:
- COV 的成本 ∝ 点位变化率(变了才发) + 每设备摊一份续期帧;
  轮询的成本 ∝ 1/轮询间隔(不变也发)。
- 延迟要求很严(<= 2 倍空载令牌圈)的点位只能轮询, 间隔取 要求延迟/2。
- 其余点位选成本更低的方式; COV 延迟上界 ≈ 一圈, 轮询延迟上界 ≈ 间隔+一圈。
- 续期间隔 t_renew: 越大越省总线, 但失效窗口 = 1.5*t_renew, 取业务可容忍
  失效窗口的 2/3。
- 总线数据帧占比超过目标时, 放宽非关键点位的轮询间隔。
"""
from __future__ import annotations

from .model import Timing, MAX_INFO_FRAMES
from .analytics import predict_rotation


class _DevRef:
    def __init__(self, addr):
        self.addr = addr


class _Pt:
    """优化器输入的轻量点位描述。"""

    def __init__(self, pid, addr, rate, max_latency):
        self.pid = pid
        self.device = _DevRef(addr)
        self.rate_day = rate
        self.rate_night = rate
        self.max_latency = max_latency
        self.mode = None
        self.poll_interval = None

    def rate(self, phase):
        return self.rate_day


def plan_bus(point_specs, baud, n_masters, t_renew=30.0, data_frac_target=0.35):
    """point_specs: [(pid, addr, change_rate, max_latency), ...]

    返回 (assignment, stats): assignment[pid] = ('cov', None) | ('poll', interval)
    """
    tm = Timing(baud)
    pts = [_Pt(pid, addr, rate, ml) for pid, addr, rate, ml in point_specs]
    T0 = n_masters * tm.token  # 空载令牌圈
    t_poll_frame = tm.poll_req + tm.poll_resp_base + tm.poll_resp_per_point
    t_cov_frame = tm.cov + tm.ack
    n_cov_dev = {}

    for p in pts:
        req = p.max_latency
        if req <= 15.0:
            # 关键点位: 轮询保底(订阅可能静默失效), 间隔留 20% 余量
            p.mode = 'poll'
            p.poll_interval = max(req * 0.8, 2 * T0)
            continue
        poll_interval = req / 2.0
        cost_poll = t_poll_frame / poll_interval            # 总线秒/秒
        cost_cov = p.rate_day * t_cov_frame + t_cov_frame / t_renew / 8.0
        # 续期按设备摊: 粗略按每设备 8 个订阅点摊一份续期帧
        if cost_cov <= cost_poll:
            p.mode = 'cov'
            n_cov_dev[p.device.addr] = 1
        else:
            p.mode = 'poll'
            p.poll_interval = poll_interval

    # 利用率检查: 数据帧时间占比
    def data_frac():
        est = predict_rotation(baud, n_masters, pts, t_renew)
        return est['data_frac'], est['T_rot']

    frac, T = data_frac()
    scale = 1.0
    while frac > data_frac_target and scale < 20:
        scale *= 1.5
        for p in pts:
            if p.mode == 'poll' and p.max_latency > 4 * T0:
                p.poll_interval = min(p.poll_interval * 1.5, p.max_latency)
        frac, T = data_frac()

    # 网关每圈帧预算可行性: 每圈需要发的帧数不能超过 MAX_INFO_FRAMES 太多
    poll_rate = sum(1.0 / p.poll_interval for p in pts if p.mode == 'poll')
    renew_rate = len(n_cov_dev) / t_renew
    frames_per_rot = (poll_rate + renew_rate) * T
    feasible = frames_per_rot <= MAX_INFO_FRAMES

    assignment = {p.pid: (p.mode, p.poll_interval) for p in pts}
    stats = dict(T_rot_pred=round(T, 3), data_frac=round(frac, 3),
                 n_cov=sum(1 for p in pts if p.mode == 'cov'),
                 n_poll=sum(1 for p in pts if p.mode == 'poll'),
                 t_renew=t_renew, frames_per_rot=round(frames_per_rot, 2),
                 feasible=feasible)
    return assignment, stats
