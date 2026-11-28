"""解析推演:令牌周期、点位延迟、令牌重建耗时。

与 simbus.model 共用同一套 Timing 常数,但只用配置和速率做闭式估算,
用来和逐帧仿真的统计结果对账。
"""
from __future__ import annotations

from .model import Timing, MAX_INFO_FRAMES, MAX_COV_FRAMES, PFM_EVERY


def predict_rotation(baud, n_masters, points, t_renew, phase='day'):
    """令牌转一圈的时间(秒), 不动点迭代求解。

    points: 可迭代对象, 元素需有 .mode, .poll_interval, .rate(phase), .device
    """
    tm = Timing(baud)
    t_tok = tm.token
    poll_rate = sum(1.0 / p.poll_interval for p in points if p.mode == 'poll')
    cov_rate_by_dev = {}
    for p in points:
        if p.mode == 'cov':
            a = p.device.addr
            cov_rate_by_dev[a] = cov_rate_by_dev.get(a, 0.0) + p.rate(phase)
    renew_rate = len(cov_rate_by_dev) / t_renew if t_renew > 0 else 0.0
    t_poll_frame = tm.poll_req + tm.poll_resp_base + tm.poll_resp_per_point
    t_cov_frame = tm.cov + tm.ack
    t_renew_frame = tm.renew + tm.ack
    t_pfm_amort = (tm.pfm + tm.reply_timeout) / PFM_EVERY

    T = n_masters * t_tok
    for _ in range(50):
        gw_frames = min(MAX_INFO_FRAMES, (poll_rate + renew_rate) * T)
        # 续期和轮询帧时长不同, 按比例拆
        tot = poll_rate + renew_rate
        f_poll = gw_frames * (poll_rate / tot if tot else 0)
        f_renew = gw_frames * (renew_rate / tot if tot else 0)
        dev_frames = sum(min(MAX_COV_FRAMES, r * T) for r in cov_rate_by_dev.values())
        T_new = (n_masters * t_tok
                 + f_poll * t_poll_frame + f_renew * t_renew_frame
                 + dev_frames * t_cov_frame + t_pfm_amort)
        if abs(T_new - T) < 1e-6:
            T = T_new
            break
        T = 0.5 * T + 0.5 * T_new
    data_frac = 0.0 if T == 0 else (T - n_masters * t_tok - t_pfm_amort) / T
    return dict(T_rot=T, n_masters=n_masters, data_frac=data_frac,
                gw_frames_per_rot=min(MAX_INFO_FRAMES, (poll_rate + renew_rate) * T))


def predict_max_latency(baud, n_masters, points, t_renew, phase='day'):
    """各类点位的最大延迟推演。

    - 轮询点: 最坏 = 轮询间隔 + 等网关拿到令牌的一圈 + 帧时
    - COV 点: 最坏 = 设备等一圈拿到令牌 + 排队(缓冲够则一圈内发完)
    """
    est = predict_rotation(baud, n_masters, points, t_renew, phase)
    T = est['T_rot']
    out = {'T_rot': T, 'poll': {}, 'cov': None}
    polls = [p for p in points if p.mode == 'poll']
    if polls:
        worst = max(p.poll_interval for p in polls)
        out['poll'] = {'max_interval': worst, 'max_latency': worst + T}
    if any(p.mode == 'cov' for p in points):
        out['cov'] = {'max_latency': T}
    return out


def predict_reinit(baud):
    """令牌重建耗时推演: 静默 no_token + 重建令牌帧。"""
    tm = Timing(baud)
    return tm.no_token + tm.token


def predict_drop_cost(baud):
    """剔除一个无响应地址的代价: 令牌帧 + 重试*(超时+令牌帧)。"""
    tm = Timing(baud)
    return tm.token + tm.token_retries * (tm.reply_timeout + tm.token)


def predict_rejoin_delay(baud, n_masters, points, t_renew, phase='day'):
    """掉线设备重新上线到被发现(PFM)的平均延迟推演。

    网关每 PFM_EVERY 圈探测一个地址, 平均扫半个地址空间。
    """
    est = predict_rotation(baud, n_masters, points, t_renew, phase)
    T = est['T_rot']
    return PFM_EVERY * T / 2.0
