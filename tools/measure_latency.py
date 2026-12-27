#!/usr/bin/env python3
"""Unambiguous end-to-end latency profiler for XGO Duck (UNO Q + STM32 + SCS15).

Why this tool exists
--------------------
Different teams often talk past each other when quoting "robot latency" because
four distinct physical quantities are commonly conflated:

  1. Single-hop numbers (~3–10 ms):
     - ONNX inference time (`T_infer`, ~2–4 ms)
     - 50 Hz async pickup wait (`T_50hz_wait`, ~5 ms median)
     - STM32 100 Hz tick work time (`T_mcu_work`, ~3.5–4.5 ms)
     - Pure servo internal dead-time after SYNC_WRITE (`T_servo_dead`, ~5–10 ms)
  2. Pure Linux <-> STM32 round-trip communication (`T_comm_rtt`, ~13–25 ms):
     - `t_tx` (Linux `bridge.notify('duck_command', seq=S)`)
       -> `t_rx_echo` (first `duck_state` with `command_seq >= S`).
     - Equals `T_bridge_down + T_tick_queue + T_mcu_work + T_bridge_up`.
  3. Pure Closed-Loop Transport Dead-Time (`T_loop_dead`, typically ~25–42 ms
     normal, ~50–65 ms P90):
     - From physical encoder sample -> STM32 -> Bridge -> 50 Hz pickup -> ONNX
       -> Bridge -> STM32 next 100 Hz tick -> SCS SYNC_WRITE (1.13 ms)
       -> Servo dead-time (`T_servo_dead`) -> motor shaft begins accelerating.
     - Exact identity (no guessing up/down split!):
         T_loop_dead = (T_comm_rtt - T_read_slot + 1.13 ms)
                       + T_50hz_wait + T_infer + T_servo_dead
     - **THIS is the ONLY quantity that belongs in MuJoCo/mjlab pure delay
       buffers (`BamActuator delay_min_lag/delay_max_lag` @ 5 ms/step +
       `obs` lag @ 20 ms/step)**, because BAM already models DC motor inertia,
       back-EMF, PD control, and friction, while EMA/ImuFilter are modeled
       separately.
  4. End-to-End Target -> Joint-Angle Tracking Lag (`T_track_raw` / `T_track_ema`,
     typically ~65–105 ms):
     - Measured by 1.5 Hz sine phase lag `Delta_phi / (2*pi*f)` and step/walk
       cross-correlation (`XCORR`).
     - Equals `T_loop_dead_cmd_side + T_motor_mech [+ T_ema]`.
     - **NEVER put `T_track` directly into simulation delay buffers**, or BAM's
       mechanical lag (~45–65 ms) is double-counted!

Modes
-----
  passive      Read-only HTTP `/api/status` timing profiler (zero motor motion).
  bridge-step  Direct 100 Hz Bridge active step + 1.5 Hz sine benchmark on UNO Q
               (exact `controller.py` wire path; zero HTTP jitter; zero
               `advanceServoTest` slew limit). Requires `--i-suspended-the-robot`.
  offline-log  Analyze existing `samples.jsonl` or `servo-feedback.log` files.
  self-test    Verify every estimator against a synthetic 100 Hz plant with known
               ground-truth delays (proves < 1 ms dead-time recovery accuracy).

Uses Python standard library only (imports `arduino.router_bridge` and `wire`
lazily only in `--mode bridge-step`).
"""
from __future__ import annotations

import argparse
from collections import defaultdict
import json
import math
import os
from pathlib import Path
import random
import statistics
import struct
import sys
import threading
import time
import urllib.request

# ---------------------------------------------------------------------------
# Hardware & Firmware Constants (verified against sketch/{duck_config,protocol,scs_bus}.h)
# ---------------------------------------------------------------------------
MOTOR_IDS = (10, 11, 12, 13, 14, 20, 21, 22, 23, 24, 30, 31, 32, 33, 34)
MOTOR_NAMES = {
    10: "left_hip_yaw",
    11: "left_hip_roll",
    12: "left_hip_pitch",
    13: "left_knee",
    14: "left_ankle",
    20: "right_hip_yaw",
    21: "right_hip_roll",
    22: "right_hip_pitch",
    23: "right_knee",
    24: "right_ankle",
    30: "neck_pitch",
    31: "head_pitch",
    32: "head_yaw",
    33: "head_roll",
    34: "mouth",
}

# Conservative mechanical limits (deg) strictly inside measured physical stops
# (docs/sim2real_hardware_truth.md). Used as a hard safety rail in bridge-step.
SAFE_LIMITS_DEG = {
    10: (-8.0, 18.0),
    11: (-30.0, 30.0),
    12: (-100.0, 55.0),
    13: (-70.0, 70.0),
    14: (-68.0, 68.0),
    20: (-18.0, 8.0),
    21: (-30.0, 30.0),
    22: (-55.0, 100.0),
    23: (-70.0, 70.0),
    24: (-68.0, 68.0),
    30: (-90.0, 45.0),
    31: (-45.0, 80.0),
    32: (-120.0, 120.0),
    33: (-18.0, 18.0),
    34: (0.0, 25.0),
}

# Exact SCS UART wire durations @ 1,000,000 baud 8N1 (10 bits/byte = 10 us/byte):
#   SYNC_WRITE (0x83): 6 hdr/cksum + 2 addr/len + 15 * 7 = 113 bytes = 1.13 ms
#   SYNC_READ  (0x82): 8 + 15 = 23 bytes = 0.23 ms
SCS_SYNC_WRITE_US = 1130.0
SCS_SYNC_READ_TX_US = 230.0
MCU_PRE_POST_OVERHEAD_US = 140.0  # mutex, IMU snapshot, StatePacket pack
MCU_TICK_US = 10000.0
DEFAULT_LEG_ALPHA = 0.35
DEFAULT_HEAD_ALPHA = 0.45
MIN_SAFE_BUS_MV = 6800

# ---------------------------------------------------------------------------
# Basic Statistics & Time Utilities (stdlib-only)
# ---------------------------------------------------------------------------


def elapsed_us(now: int, before: int) -> int:
    return (int(now) - int(before)) & 0xFFFFFFFF


def signed_elapsed_us(now: int, before: int) -> int:
    d = (int(now) - int(before)) & 0xFFFFFFFF
    return d - 0x100000000 if d >= 0x80000000 else d


def percentile(sorted_vals: list[float], p: float) -> float:
    if not sorted_vals:
        return float("nan")
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = (len(sorted_vals) - 1) * (p / 100.0)
    lo = int(math.floor(pos))
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def summarize(vals: list[float]) -> dict | None:
    clean = sorted(float(v) for v in vals if v is not None and math.isfinite(float(v)))
    if not clean:
        return None
    return {
        "n": len(clean),
        "min": round(clean[0], 3),
        "p10": round(percentile(clean, 10.0), 3),
        "p50": round(percentile(clean, 50.0), 3),
        "mean": round(sum(clean) / len(clean), 3),
        "p90": round(percentile(clean, 90.0), 3),
        "p99": round(percentile(clean, 99.0), 3),
        "max": round(clean[-1], 3),
    }


def fmt_stat(st: dict | None, unit: str = "ms") -> str:
    if not st:
        return "N/A"
    return (
        f"P50={st['p50']:.2f}{unit}  mean={st['mean']:.2f}{unit}  "
        f"[P10={st['p10']:.2f}, P90={st['p90']:.2f}, max={st['max']:.2f}] (n={st['n']})"
    )


def estimate_read_slot_us(work_us: float, joint_idx: int, diag_servo_wait_us: float | None = None) -> float:
    """Estimated offset (us) from STM32 tick `start` to when servo `joint_idx` replies.

    Inside STM32 `controlTask`:
      0 .. 1130 us : SYNC_WRITE (113 B @ 1 Mbps)
      1130 .. 1360 : SYNC_READ TX (23 B @ 1 Mbps)
      1360 .. 1360 + servo_wait_us : 15 sequential servo replies in MOTOR_IDS order.
    """
    if diag_servo_wait_us is not None and diag_servo_wait_us > 500.0:
        wait_us = float(diag_servo_wait_us)
    else:
        wait_us = max(500.0, float(work_us) - SCS_SYNC_WRITE_US - SCS_SYNC_READ_TX_US - MCU_PRE_POST_OVERHEAD_US)
    frac = (joint_idx + 0.5) / float(len(MOTOR_IDS))
    return SCS_SYNC_WRITE_US + SCS_SYNC_READ_TX_US + frac * wait_us


def theoretical_ema_phase_lag_ms(alpha: float, freq_hz: float, fs_hz: float = 50.0) -> float:
    """Exact phase delay (ms) of y[k] = alpha*y[k-1] + (1-alpha)*u[k] at `freq_hz`."""
    if alpha <= 0.0:
        return 0.0
    w = 2.0 * math.pi * freq_hz / fs_hz
    phi = math.atan2(alpha * math.sin(w), 1.0 - alpha * math.cos(w))
    return (phi / (2.0 * math.pi * freq_hz)) * 1000.0


# ---------------------------------------------------------------------------
# Physics-Based Step-Response & Sine-Phase Estimators
# ---------------------------------------------------------------------------


def _dc_ramp_shape(tau_ms: float, tau_m_ms: float) -> float:
    """Velocity-saturated DC-motor displacement shape: tau - tau_m*(1 - exp(-tau/tau_m))."""
    if tau_ms <= 0.0:
        return 0.0
    if tau_m_ms <= 1e-4:
        return tau_ms
    r = tau_ms / tau_m_ms
    if r > 40.0:
        return tau_ms - tau_m_ms
    return tau_ms - tau_m_ms * (1.0 - math.exp(-r))


def fit_servo_dead_time_step(
    ts_ms: list[float],
    signed_disp_deg: list[float],
    step_mag_deg: float,
) -> dict:
    """Estimate pure servo dead-time (ms) after SYNC_WRITE completion from one step.

    Returns complementary quantities (all relative to t=0 == `t_write_end`):
      - `dead_dc_onset_ms`:   (PRIMARY) Weighted DC-motor exponential-acceleration
                              onset `t_d` fitted strictly up to the peak-velocity
                              inflection point (`disp <= 0.55 * final_disp`, before
                              PD deceleration). Globally optimal closed-form over
                              `(t_d, tau_m)` — verified < 0.6 ms error across linear
                              2nd-order AND nonlinear PWM-saturated BAM HLS1910!
      - `dead_quad_ms`:       2-point quadratic `sqrt(disp)` x-intercept on the
                              first two cleanly moving samples (pure acceleration).
      - `thresh_0p5deg_ms`:   Linearly interpolated 0.5 deg crossing (hard upper bound).
      - `thresh_1p0deg_ms`:   Linearly interpolated 1.0 deg crossing.
      - `t10_ms`, `t50_ms`, `t90_ms`, `rise_10_90_ms`: mechanical tracking times.
    """
    res: dict[str, float | None] = {
        "dead_dc_onset_ms": None,
        "dead_quad_ms": None,
        "thresh_0p5deg_ms": None,
        "thresh_1p0deg_ms": None,
        "t10_ms": None,
        "t50_ms": None,
        "t90_ms": None,
        "rise_10_90_ms": None,
        "final_disp_deg": None,
        "onset_tau_m_ms": None,
        "onset_rmse_deg": None,
    }
    if len(ts_ms) < 4 or step_mag_deg < 3.0:
        return res

    # Estimate achieved steady-state displacement (median of tail after 180 ms, or max)
    tail = [d for t, d in zip(ts_ms, signed_disp_deg) if t >= 180.0]
    if len(tail) >= 3:
        final_disp = statistics.median(tail)
    else:
        final_disp = max(signed_disp_deg)
    res["final_disp_deg"] = round(final_disp, 3)
    if final_disp < max(3.0, 0.30 * step_mag_deg):
        return res

    def interp_crossing(level: float) -> float | None:
        for i in range(1, len(ts_ms)):
            y0, y1 = signed_disp_deg[i - 1], signed_disp_deg[i]
            if y0 < level <= y1 and (y1 - y0) > 1e-6:
                frac = (level - y0) / (y1 - y0)
                return ts_ms[i - 1] + frac * (ts_ms[i] - ts_ms[i - 1])
        return None

    t05 = interp_crossing(0.5)
    t10d = interp_crossing(1.0)
    t10 = interp_crossing(0.10 * final_disp)
    t50 = interp_crossing(0.50 * final_disp)
    t90 = interp_crossing(0.90 * final_disp)
    if t05 is not None:
        res["thresh_0p5deg_ms"] = round(t05, 3)
    if t10d is not None:
        res["thresh_1p0deg_ms"] = round(t10d, 3)
    if t10 is not None:
        res["t10_ms"] = round(t10, 3)
    if t50 is not None:
        res["t50_ms"] = round(t50, 3)
    if t90 is not None:
        res["t90_ms"] = round(t90, 3)
    if t10 is not None and t90 is not None and t90 > t10:
        res["rise_10_90_ms"] = round(t90 - t10, 3)

    # 1) 2-point quadratic onset on first two strictly moving points >= 0.30 deg
    moving_pts = [
        (t, d)
        for t, d in zip(ts_ms, signed_disp_deg)
        if t >= 0.0 and 0.30 <= d <= 0.55 * final_disp
    ]
    if len(moving_pts) >= 2:
        (t1, d1), (t2, d2) = moving_pts[0], moving_pts[1]
        if d2 > d1 + 0.15 and t2 > t1 + 1.0:
            s1, s2 = math.sqrt(d1), math.sqrt(d2)
            slope = (s2 - s1) / (t2 - t1)
            if slope > 1e-6:
                td_q = t1 - s1 / slope
                if -1.0 <= td_q <= t1:
                    res["dead_quad_ms"] = round(max(0.0, td_q), 3)

    # 2) PRIMARY: Inflection-truncated weighted DC-motor exponential-acceleration onset fit
    # Stops right at peak-velocity inflection (before PD deceleration bends the curve),
    # weighting early samples by 1/(0.3 + y) so onset frames anchor t_d cleanly.
    early: list[tuple[float, float]] = []
    max_dy = 0.0
    for t, d in zip(ts_ms, signed_disp_deg):
        if t < 0.0:
            continue
        if len(early) >= 4:
            dy = d - early[-1][1]
            if d > 0.55 * final_disp or (max_dy > 0.4 and dy < 0.96 * max_dy):
                break
            max_dy = max(max_dy, dy)
        elif early:
            max_dy = max(max_dy, d - early[-1][1])
        early.append((t, d))
        if len(early) >= 7:
            break

    if len(early) >= 4 and max(d for _, d in early) >= 1.5:
        ws = [1.0 / (0.3 + max(0.0, d)) for _, d in early]
        tau_grid = [3.0 * (45.0 ** (i / 29.0)) for i in range(30)]
        best_err = float("inf")
        best_td = None
        best_tm = 15.0
        best_v = 0.0
        for td_i in range(0, 126):  # 0.0 .. 25.0 ms @ 0.2 ms
            td = td_i * 0.2
            for tm in tau_grid:
                num = 0.0
                den = 0.0
                phis = []
                for (t, d), w in zip(early, ws):
                    p = _dc_ramp_shape(t - td, tm)
                    phis.append(p)
                    num += w * p * d
                    den += w * p * p
                if den < 1e-12 or num <= 0.0:
                    continue
                v = num / den
                err = sum(w * (d - v * p) ** 2 for (_, d), p, w in zip(early, phis, ws))
                if err < best_err:
                    best_err = err
                    best_td = td
                    best_tm = tm
                    best_v = v
        if best_td is not None:
            td0, tm0 = best_td, best_tm
            for k in range(-8, 9):
                td = max(0.0, td0 + k * 0.05)
                for m in range(-5, 6):
                    tm = max(1.0, tm0 * (1.0 + 0.04 * m))
                    num = 0.0
                    den = 0.0
                    phis = []
                    for (t, d), w in zip(early, ws):
                        p = _dc_ramp_shape(t - td, tm)
                        phis.append(p)
                        num += w * p * d
                        den += w * p * p
                    if den < 1e-12 or num <= 0.0:
                        continue
                    v = num / den
                    err = sum(w * (d - v * p) ** 2 for (_, d), p, w in zip(early, phis, ws))
                    if err < best_err:
                        best_err = err
                        best_td = td
                        best_tm = tm
                        best_v = v
            rmse = math.sqrt(
                sum((d - best_v * _dc_ramp_shape(t - best_td, best_tm)) ** 2 for t, d in early)
                / len(early)
            )
            res["dead_dc_onset_ms"] = round(best_td, 3)
            res["onset_tau_m_ms"] = round(best_tm, 2)
            res["onset_rmse_deg"] = round(rmse, 3)

    return res


def fit_sine_phasor(times_s: list[float], values: list[float], freq_hz: float) -> tuple[float, float, float]:
    """Exact least-squares harmonic fit: y(t) = c0 + a*cos(w*t) + b*sin(w*t).

    Works accurately even with non-uniform sampling timestamps (e.g. real Bridge
    or HTTP jitter). Returns `(amplitude, phase_rad, r2)` where
    `y(t) ≈ c0 + amplitude * cos(w*t - phase_rad)`, so larger `phase_rad` means
    a LATER (delayed) waveform!
    """
    n = len(times_s)
    if n < 8:
        return 0.0, 0.0, 0.0
    w = 2.0 * math.pi * freq_hz
    # Solve 3x3 normal equations [1, cos, sin] via Gaussian elimination
    s11 = float(n)
    s12 = s13 = s22 = s23 = s33 = 0.0
    y1 = y2 = y3 = 0.0
    for t, y in zip(times_s, values):
        c = math.cos(w * t)
        s = math.sin(w * t)
        s12 += c
        s13 += s
        s22 += c * c
        s23 += c * s
        s33 += s * s
        y1 += y
        y2 += c * y
        y3 += s * y

    A = [
        [s11, s12, s13, y1],
        [s12, s22, s23, y2],
        [s13, s23, s33, y3],
    ]
    for col in range(3):
        piv = max(range(col, 3), key=lambda r: abs(A[r][col]))
        if abs(A[piv][col]) < 1e-12:
            return 0.0, 0.0, 0.0
        A[col], A[piv] = A[piv], A[col]
        div = A[col][col]
        for j in range(col, 4):
            A[col][j] /= div
        for r in range(3):
            if r != col:
                f = A[r][col]
                for j in range(col, 4):
                    A[r][j] -= f * A[col][j]

    c0, a, b = A[0][3], A[1][3], A[2][3]
    amp = math.hypot(a, b)
    # a*cos(wt) + b*sin(wt) = amp * cos(wt - phi), with phi = atan2(b, a)
    phi = math.atan2(b, a)
    y_mean = y1 / n
    ss_tot = sum((y - y_mean) ** 2 for y in values)
    ss_res = sum((y - (c0 + a * math.cos(w * t) + b * math.sin(w * t))) ** 2 for t, y in zip(times_s, values))
    r2 = 1.0 - ss_res / ss_tot if ss_tot > 1e-12 else 0.0
    return amp, phi, r2


def phase_lag_ms(phi_ref: float, phi_resp: float, freq_hz: float) -> float:
    """Lag (ms) of `resp` behind `ref`, wrapped cleanly into `[-T/4, +3T/4]`."""
    dphi = (phi_resp - phi_ref) % (2.0 * math.pi)
    if dphi > 1.5 * math.pi:
        dphi -= 2.0 * math.pi
    return (dphi / (2.0 * math.pi * freq_hz)) * 1000.0


def xcorr_lag_ms(
    t_ref_s: list[float],
    y_ref: list[float],
    t_resp_s: list[float],
    y_resp: list[float],
    *,
    dt_ms: float = 1.0,
    min_lag_ms: float = -20.0,
    max_lag_ms: float = 220.0,
) -> tuple[float | None, float]:
    """Compute normalized cross-correlation lag (ms) where `y_resp(t + lag) ≈ y_ref(t)`."""
    if len(t_ref_s) < 6 or len(t_resp_s) < 6:
        return None, 0.0
    t0 = max(t_ref_s[0], t_resp_s[0])
    t1 = min(t_ref_s[-1], t_resp_s[-1])
    if t1 - t0 < 0.25:
        return None, 0.0

    dt_s = dt_ms / 1000.0
    n_grid = int((t1 - t0) / dt_s) + 1
    if n_grid < 100:
        return None, 0.0

    def interp_series(ts: list[float], ys: list[float]) -> list[float]:
        out = []
        idx = 0
        m = len(ts)
        for k in range(n_grid):
            tg = t0 + k * dt_s
            while idx + 1 < m and ts[idx + 1] < tg:
                idx += 1
            if idx + 1 >= m:
                out.append(ys[-1])
            elif ts[idx] >= tg:
                out.append(ys[idx])
            else:
                frac = (tg - ts[idx]) / max(1e-12, ts[idx + 1] - ts[idx])
                out.append(ys[idx] + frac * (ys[idx + 1] - ys[idx]))
        return out

    xr = interp_series(t_ref_s, y_ref)
    xs = interp_series(t_resp_s, y_resp)

    def normalize(arr: list[float]) -> list[float] | None:
        mu = sum(arr) / len(arr)
        d = [v - mu for v in arr]
        norm = math.sqrt(sum(v * v for v in d))
        if norm < 1e-6:
            return None
        return [v / norm for v in d]

    nr = normalize(xr)
    ns = normalize(xs)
    if nr is None or ns is None:
        return None, 0.0

    lo_k = int(round(min_lag_ms / dt_ms))
    hi_k = int(round(max_lag_ms / dt_ms))
    best_r = -2.0
    best_k = None
    for k in range(lo_k, hi_k + 1):
        if k >= 0:
            a_lo, a_hi = 0, n_grid - k
            b_lo = k
        else:
            a_lo, a_hi = -k, n_grid
            b_lo = 0
        span = a_hi - a_lo
        if span < 50:
            continue
        dot = 0.0
        na = 0.0
        nb = 0.0
        for j in range(span):
            va = nr[a_lo + j]
            vb = ns[b_lo + j]
            dot += va * vb
            na += va * va
            nb += vb * vb
        denom = math.sqrt(na * nb)
        if denom < 1e-12:
            continue
        r = dot / denom
        if r > best_r:
            best_r = r
            best_k = k
    if best_k is None:
        return None, 0.0
    return round(best_k * dt_ms, 2), round(best_r, 4)


# ---------------------------------------------------------------------------
# Closed-Loop Budget Computation (Exact Algebra, Zero Up/Down Guessing)
# ---------------------------------------------------------------------------


def compute_closed_loop_budget(
    *,
    comm_rtt_stats: dict | None,
    read_slot_ms: float,
    servo_dead_stats: dict | None,
    pickup_wait_stats: dict | None,
    infer_ms_assumed: float,
    imu_age_stats: dict | None = None,
) -> dict:
    """Combine directly measured hops into the unambiguous pure closed-loop dead-time.

    Exact algebraic identity:
        T_comm_rtt = T_bridge_down + T_tick_queue + T_mcu_work + T_bridge_up
        T_mcu_work = T_read_slot + T_post_read
    Therefore:
        (T_post_read + T_bridge_up) + (T_bridge_down + T_tick_queue + 1.13 ms)
          == T_comm_rtt - T_read_slot + 1.13 ms

    Adding the Linux 50 Hz pickup wait (`T_50hz_wait`), ONNX inference (`T_infer`),
    and pure servo dead-time after SYNC_WRITE (`T_servo_dead`) yields the exact
    pure closed-loop transport dead-time `T_loop_dead` WITHOUT guessing the
    asymmetric split between `T_bridge_up` and `T_bridge_down`!
    """
    sync_write_ms = SCS_SYNC_WRITE_US / 1000.0
    wait_p50 = pickup_wait_stats["p50"] if pickup_wait_stats else 5.0
    wait_mean = pickup_wait_stats["mean"] if pickup_wait_stats else 5.0
    wait_p90 = pickup_wait_stats["p90"] if pickup_wait_stats else 9.0

    rtt_p50 = comm_rtt_stats["p50"] if comm_rtt_stats else None
    rtt_mean = comm_rtt_stats["mean"] if comm_rtt_stats else None
    rtt_p90 = comm_rtt_stats["p90"] if comm_rtt_stats else None

    sd_p50 = servo_dead_stats["p50"] if servo_dead_stats else None
    sd_mean = servo_dead_stats["mean"] if servo_dead_stats else None
    sd_p90 = servo_dead_stats["p90"] if servo_dead_stats else None

    def calc(rtt: float | None, wait: float, sd: float | None) -> float | None:
        if rtt is None or sd is None:
            return None
        return round((rtt - read_slot_ms + sync_write_ms) + wait + infer_ms_assumed + sd, 2)

    loop_p50 = calc(rtt_p50, wait_p50, sd_p50)
    loop_mean = calc(rtt_mean, wait_mean, sd_mean)
    # Realistic P90: don't naively sum worst-case independent tails; report both
    # root-sum-square (RSS) P90 and strict additive P90 so there is zero ambiguity.
    loop_p90_additive = calc(rtt_p90, wait_p90, sd_p90)
    loop_p90_rss = None
    if loop_mean is not None and rtt_p90 is not None and sd_p90 is not None:
        dr = max(0.0, rtt_p90 - rtt_mean)
        dw = max(0.0, wait_p90 - wait_mean)
        ds = max(0.0, sd_p90 - sd_mean)
        loop_p90_rss = round(loop_mean + math.sqrt(dr * dr + dw * dw + ds * ds), 2)

    # Map to mjlab simulation parameters (physics dt = 5 ms, ctrl dt = 20 ms)
    # In mjlab: `BamActuator` uses `delay_min_lag..delay_max_lag` (5 ms steps)
    # and does NOT add `1910_m6.json["command_delay"]`, while obs terms use
    # `delay_min_lag..delay_max_lag` (20 ms steps).
    sim_mapping = None
    if loop_p50 is not None and loop_p90_rss is not None:
        # Typical range: P10 (approx mean - (p90_rss - mean)) to P90_rss
        spread = max(5.0, loop_p90_rss - loop_mean)
        lo_ms = max(10.0, loop_mean - spread)
        hi_ms = loop_p90_rss
        # If obs_lag is kept at 0..1 control step (0..20 ms, avg 10 ms) for IMU/vel
        # and 0 for joint_pos, put the full pure loop dead-time (or minus obs_lag) into
        # BamActuator delay buffer (5 ms steps):
        bam_only_min_steps = max(1, int(round(lo_ms / 5.0)))
        bam_only_max_steps = max(bam_only_min_steps + 1, int(round(hi_ms / 5.0)))
        # Also show split recommendation when obs_lag=0..1 step (avg 10 ms) is enabled:
        split_min_steps = max(1, int(round(max(5.0, lo_ms - 5.0) / 5.0)))
        split_max_steps = max(split_min_steps + 1, int(round(max(15.0, hi_ms - 10.0) / 5.0)))
        sim_mapping = {
            "pure_loop_dead_typical_range_ms": [round(lo_ms, 1), round(hi_ms, 1)],
            "option_a_all_in_bam_5ms_steps": {
                "bam_delay_min_lag": bam_only_min_steps,
                "bam_delay_max_lag": bam_only_max_steps,
                "bam_delay_ms": [bam_only_min_steps * 5, bam_only_max_steps * 5],
                "obs_joint_pos_lag_steps": [0, 0],
                "note": "Put full pure closed-loop dead-time into BamActuator (5 ms/step); keep joint_vel lag=1 for servo speed filter.",
            },
            "option_b_split_bam_plus_obs_lag": {
                "bam_delay_min_lag": split_min_steps,
                "bam_delay_max_lag": split_max_steps,
                "bam_delay_ms": [split_min_steps * 5, split_max_steps * 5],
                "obs_imu_lag_steps": [0, 1],
                "obs_joint_pos_lag_steps": [0, 0],
                "obs_joint_vel_lag_steps": [1, 1],
                "note": "Matches current mjlab structure where IMU obs has 0..1 ctrl-step (0..20 ms) lag and BamActuator holds remaining dead-time.",
            },
            "do_not_double_count": (
                "Do NOT put T_track_raw (~70-90 ms) or T_track_ema (~80-105 ms) into "
                "BamActuator delay_min_lag/delay_max_lag! BAM already simulates motor "
                "inertia/PD/back-EMF (~45-65 ms), and runtime EMA/ImuFilter are modeled separately."
            ),
        }

    return {
        "T_comm_rtt_minus_read_slot_plus_write_ms": (
            round(rtt_mean - read_slot_ms + sync_write_ms, 2) if rtt_mean is not None else None
        ),
        "T_read_slot_ms": round(read_slot_ms, 2),
        "T_sync_write_wire_ms": round(sync_write_ms, 2),
        "T_50hz_wait_ms": {"p50": round(wait_p50, 2), "mean": round(wait_mean, 2), "p90": round(wait_p90, 2)},
        "T_infer_ms_used": round(infer_ms_assumed, 2),
        "T_imu_age_at_mcu_ms": imu_age_stats,
        "T_servo_dead_ms": servo_dead_stats,
        "T_loop_dead_p50_ms": loop_p50,
        "T_loop_dead_mean_ms": loop_mean,
        "T_loop_dead_p90_rss_ms": loop_p90_rss,
        "T_loop_dead_p90_additive_ms": loop_p90_additive,
        "sim_mapping": sim_mapping,
    }


# ---------------------------------------------------------------------------
# Analysis Engine for Bridge Step + Sine Traces (used by bridge-step & self-test)
# ---------------------------------------------------------------------------


def analyze_bridge_experiment(
    *,
    joint_id: int,
    frames: list[dict],
    step_events: list[dict],
    sine_raw: dict | None,
    sine_ema: dict | None,
    infer_ms_assumed: float,
    diag_servo_wait_us: float | None = None,
) -> dict:
    """Analyze a complete 100 Hz Bridge capture with zero ambiguity."""
    joint_idx = MOTOR_IDS.index(joint_id)

    # 1) General 100 Hz telemetry health & MCU timing
    rx_dt_ms = []
    mcu_period_ms = []
    mcu_work_ms = []
    imu_age_ms = []
    seq_gaps = 0
    for i, fr in enumerate(frames):
        mcu_period_ms.append(fr["period_us"] / 1000.0)
        mcu_work_ms.append(fr["work_us"] / 1000.0)
        imu_age = elapsed_us(fr["sample_us"], fr["imu_us"])
        if imu_age < 500_000:
            imu_age_ms.append(imu_age / 1000.0)
        if i > 0:
            rx_dt_ms.append((fr["t_rx"] - frames[i - 1]["t_rx"]) * 1000.0)
            step = elapsed_us(fr["seq"], frames[i - 1]["seq"])
            if 1 < step < 1000:
                seq_gaps += step - 1

    work_stats = summarize(mcu_work_ms)
    mean_work_us = (work_stats["mean"] * 1000.0) if work_stats else 4000.0
    read_slot_ms = estimate_read_slot_us(mean_work_us, joint_idx, diag_servo_wait_us) / 1000.0

    # 2) Step response decomposition
    bridge_call_ms_list = []
    comm_rtt_ms_list = []
    pickup_phase_ms_list = []
    dead_dc_onset_list = []
    dead_quad_list = []
    thresh_0p5_list = []
    thresh_1p0_list = []
    t10_list = []
    t50_list = []
    t90_list = []
    rise_10_90_list = []
    tick_profiles: dict[int, list[float]] = defaultdict(list)
    per_step_details = []

    for ev in step_events:
        t_tx = ev["t_tx"]
        cmd_seq = ev["cmd_seq"]
        q_from = ev["q_from"]
        q_to = ev["q_to"]
        step_delta = q_to - q_from
        step_mag = abs(step_delta)
        sgn = 1.0 if step_delta >= 0 else -1.0

        if "t_tx_after" in ev:
            bridge_call_ms_list.append((ev["t_tx_after"] - t_tx) * 1000.0)
        if "pickup_phase_ms" in ev and ev["pickup_phase_ms"] is not None:
            pickup_phase_ms_list.append(ev["pickup_phase_ms"])

        # Find first frame where STM32 acknowledged cmd_seq
        echo_idx = None
        for idx, fr in enumerate(frames):
            if fr["t_rx"] >= t_tx - 0.002 and signed_elapsed_us(fr["command_seq"], cmd_seq) >= 0:
                echo_idx = idx
                break
        if echo_idx is None:
            continue

        echo_fr = frames[echo_idx]
        comm_rtt_ms = (echo_fr["t_rx"] - t_tx) * 1000.0
        comm_rtt_ms_list.append(comm_rtt_ms)

        # Baseline angle right before the echo tick (average of up to 3 pre-echo frames)
        pre_angles = [frames[k]["angle"] for k in range(max(0, echo_idx - 3), echo_idx)]
        q_base = statistics.mean(pre_angles) if pre_angles else echo_fr["angle"]

        # Exact STM32 clock of SYNC_WRITE completion for the echo tick
        t_tick_start_us = (echo_fr["sample_us"] - echo_fr["work_us"]) & 0xFFFFFFFF
        t_write_end_us = (t_tick_start_us + int(round(SCS_SYNC_WRITE_US))) & 0xFFFFFFFF

        # Collect window [echo_idx .. echo_idx + 35] (~350 ms)
        ts_from_write_ms = []
        signed_disp = []
        for offset in range(0, 36):
            k = echo_idx + offset
            if k >= len(frames):
                break
            fr = frames[k]
            # Stop if another step command was issued and echoed
            if offset > 0 and signed_elapsed_us(fr["command_seq"], cmd_seq) > 0:
                if abs(fr["target"] - q_to) > 1.0:
                    break
            fr_tick_start_us = (fr["sample_us"] - fr["work_us"]) & 0xFFFFFFFF
            rslot_us = estimate_read_slot_us(fr["work_us"], joint_idx, diag_servo_wait_us)
            t_read_us = (fr_tick_start_us + int(round(rslot_us))) & 0xFFFFFFFF
            dt_ms = signed_elapsed_us(t_read_us, t_write_end_us) / 1000.0
            disp = sgn * (fr["angle"] - q_base)
            ts_from_write_ms.append(dt_ms)
            signed_disp.append(disp)
            if offset <= 8:
                tick_profiles[offset].append(disp)

        fit = fit_servo_dead_time_step(ts_from_write_ms, signed_disp, step_mag)
        if fit["dead_dc_onset_ms"] is not None:
            dead_dc_onset_list.append(fit["dead_dc_onset_ms"])
        if fit["dead_quad_ms"] is not None:
            dead_quad_list.append(fit["dead_quad_ms"])
        if fit["thresh_0p5deg_ms"] is not None:
            thresh_0p5_list.append(fit["thresh_0p5deg_ms"])
        if fit["thresh_1p0deg_ms"] is not None:
            thresh_1p0_list.append(fit["thresh_1p0deg_ms"])
        if fit["t10_ms"] is not None:
            t10_list.append(fit["t10_ms"])
        if fit["t50_ms"] is not None:
            t50_list.append(fit["t50_ms"])
        if fit["t90_ms"] is not None:
            t90_list.append(fit["t90_ms"])
        if fit["rise_10_90_ms"] is not None:
            rise_10_90_list.append(fit["rise_10_90_ms"])

        per_step_details.append(
            {
                "cmd_seq": cmd_seq,
                "step_deg": round(step_delta, 2),
                "comm_rtt_ms": round(comm_rtt_ms, 2),
                "fit": fit,
            }
        )

    # Raw tick-by-tick displacement profile after SYNC_WRITE
    tick_profile_summary = []
    for k in sorted(tick_profiles.keys()):
        approx_t_ms = round(k * 10.0 + (read_slot_ms - SCS_SYNC_WRITE_US / 1000.0), 2)
        vals = tick_profiles[k]
        st = summarize(vals)
        pct_gt_0p3 = round(100.0 * sum(1 for v in vals if v >= 0.3) / len(vals), 1) if vals else 0.0
        pct_gt_1p0 = round(100.0 * sum(1 for v in vals if v >= 1.0) / len(vals), 1) if vals else 0.0
        tick_profile_summary.append(
            {
                "tick_offset": k,
                "approx_ms_after_sync_write_end": approx_t_ms,
                "disp_deg_p50": st["p50"] if st else None,
                "disp_deg_mean": st["mean"] if st else None,
                "pct_moved_ge_0p3deg": pct_gt_0p3,
                "pct_moved_ge_1p0deg": pct_gt_1p0,
                "n": len(vals),
            }
        )

    # 3) Sine-wave tracking lag analysis (raw vs EMA)
    def analyze_sine(block: dict | None) -> dict | None:
        if not block:
            return None
        freq_hz = block["freq_hz"]
        t_start = block["t_start"] + block.get("trim_s", 1.0)
        t_end = block["t_end"]
        cmds = [(c["t_tx"] - t_start, c["q_raw"], c["q_sent"]) for c in block["commands"] if t_start <= c["t_tx"] <= t_end]
        fsub = [
            (fr["t_rx"] - t_start, fr["target"], fr["angle"])
            for fr in frames
            if t_start <= fr["t_rx"] <= t_end
        ]
        if len(cmds) < 20 or len(fsub) < 40:
            return None
        t_cmd = [x[0] for x in cmds]
        q_raw = [x[1] for x in cmds]
        q_sent = [x[2] for x in cmds]
        t_fb = [x[0] for x in fsub]
        q_echo = [x[1] for x in fsub]
        q_act = [x[2] for x in fsub]

        amp_raw, phi_raw, r2_raw = fit_sine_phasor(t_cmd, q_raw, freq_hz)
        amp_sent, phi_sent, r2_sent = fit_sine_phasor(t_cmd, q_sent, freq_hz)
        amp_echo, phi_echo, r2_echo = fit_sine_phasor(t_fb, q_echo, freq_hz)
        amp_act, phi_act, r2_act = fit_sine_phasor(t_fb, q_act, freq_hz)

        # Also XCORR cross-check
        xc_sent_echo, xc_sent_echo_r = xcorr_lag_ms(t_cmd, q_sent, t_fb, q_echo, min_lag_ms=-10, max_lag_ms=80)
        xc_raw_act, xc_raw_act_r = xcorr_lag_ms(t_cmd, q_raw, t_fb, q_act, min_lag_ms=0, max_lag_ms=220)
        xc_echo_act, xc_echo_act_r = xcorr_lag_ms(t_fb, q_echo, t_fb, q_act, min_lag_ms=0, max_lag_ms=200)

        return {
            "freq_hz": freq_hz,
            "ema_alpha": block.get("ema_alpha", 0.0),
            "amp_raw_deg": round(amp_raw, 2),
            "amp_sent_deg": round(amp_sent, 2),
            "amp_actual_deg": round(amp_act, 2),
            "gain_actual_over_raw": round(amp_act / amp_raw, 3) if amp_raw > 1e-3 else None,
            "r2_actual": round(r2_act, 4),
            "phase_lag_ema_only_ms": round(phase_lag_ms(phi_raw, phi_sent, freq_hz), 2),
            "phase_lag_sent_to_echo_ms": round(phase_lag_ms(phi_sent, phi_echo, freq_hz), 2),
            "phase_lag_echo_to_actual_ms": round(phase_lag_ms(phi_echo, phi_act, freq_hz), 2),
            "phase_lag_raw_to_actual_ms": round(phase_lag_ms(phi_raw, phi_act, freq_hz), 2),
            "xcorr_sent_to_echo_ms": xc_sent_echo,
            "xcorr_echo_to_actual_ms": xc_echo_act,
            "xcorr_raw_to_actual_ms": xc_raw_act,
            "xcorr_r": {"sent_echo": xc_sent_echo_r, "echo_act": xc_echo_act_r, "raw_act": xc_raw_act_r},
        }

    sine_raw_res = analyze_sine(sine_raw)
    sine_ema_res = analyze_sine(sine_ema)
    ema_delta_measured = None
    ema_delta_theory = None
    if sine_raw_res and sine_ema_res:
        ema_delta_measured = round(
            sine_ema_res["phase_lag_raw_to_actual_ms"] - sine_raw_res["phase_lag_raw_to_actual_ms"], 2
        )
        ema_delta_theory = round(
            theoretical_ema_phase_lag_ms(sine_ema_res["ema_alpha"], sine_ema_res["freq_hz"]), 2
        )

    # 4) Closed-loop pure dead-time budget
    comm_rtt_stats = summarize(comm_rtt_ms_list)
    # Primary servo dead-time: weighted DC-motor onset fit, falling back to quadratic check
    primary_servo_dead = summarize(dead_dc_onset_list) or summarize(dead_quad_list)
    # Compute exact async 50 Hz policy pickup wait (`feedback_age_ms`) across the full
    # captured 100 Hz `t_rx` arrival stream (10 uniformly-spaced 2 ms phase offsets ->
    # thousands of samples; captures BOTH nominal Uniform[0, 10 ms] AND real Bridge RX jitter!).
    rx_times = [fr["t_rx"] for fr in frames]
    async_waits_ms: list[float] = []
    if len(rx_times) >= 20:
        t_begin = rx_times[0] + 0.02
        t_finish = rx_times[-1] - 0.005
        for ph in range(10):
            tw = t_begin + (ph + 0.5) * 0.001
            idx = 0
            n_rx = len(rx_times)
            while tw < t_finish:
                while idx + 1 < n_rx and rx_times[idx + 1] <= tw:
                    idx += 1
                age_ms = (tw - rx_times[idx]) * 1000.0
                if 0.0 <= age_ms < 250.0:
                    async_waits_ms.append(age_ms)
                tw += 0.020
    pickup_stats = summarize(async_waits_ms) if len(async_waits_ms) >= 50 else (
        summarize(pickup_phase_ms_list) if len(pickup_phase_ms_list) >= 8 else None
    )
    budget = compute_closed_loop_budget(
        comm_rtt_stats=comm_rtt_stats,
        read_slot_ms=read_slot_ms,
        servo_dead_stats=primary_servo_dead,
        pickup_wait_stats=pickup_stats,
        infer_ms_assumed=infer_ms_assumed,
        imu_age_stats=summarize(imu_age_ms),
    )

    return {
        "joint_id": joint_id,
        "joint_name": MOTOR_NAMES.get(joint_id, f"id_{joint_id}"),
        "n_frames": len(frames),
        "n_steps": len(per_step_details),
        "seq_gaps": seq_gaps,
        "telemetry_ms": {
            "rx_interval_ms": summarize(rx_dt_ms),
            "mcu_period_ms": summarize(mcu_period_ms),
            "mcu_work_ms": work_stats,
            "imu_age_at_mcu_ms": summarize(imu_age_ms),
            "bridge_notify_call_ms": summarize(bridge_call_ms_list),
            "est_joint_read_slot_ms": round(read_slot_ms, 2),
        },
        "step_latency_ms": {
            "T_comm_rtt_ms": comm_rtt_stats,
            "T_servo_dead_dc_onset_ms": summarize(dead_dc_onset_list),
            "T_servo_dead_quad_ms": summarize(dead_quad_list),
            "T_servo_thresh_0p5deg_ms": summarize(thresh_0p5_list),
            "T_servo_thresh_1p0deg_ms": summarize(thresh_1p0_list),
            "T_mech_t10_ms": summarize(t10_list),
            "T_mech_t50_ms": summarize(t50_list),
            "T_mech_t90_ms": summarize(t90_list),
            "T_mech_rise_10_90_ms": summarize(rise_10_90_list),
            "tick_profile_after_sync_write_end": tick_profile_summary,
        },
        "sine_tracking": {
            "raw_no_ema": sine_raw_res,
            "with_runtime_ema": sine_ema_res,
            "ema_added_lag_measured_ms": ema_delta_measured,
            "ema_added_lag_theory_ms": ema_delta_theory,
        },
        "closed_loop_budget": budget,
        "steps": per_step_details,
    }


# ---------------------------------------------------------------------------
# Mode 1: Passive Read-Only HTTP Profiler
# ---------------------------------------------------------------------------


def run_passive(args: argparse.Namespace) -> dict:
    url = args.url.rstrip("/") + "/api/status"
    interval = 1.0 / max(1.0, args.poll_hz)
    samples = []
    http_rtt_ms = []
    t0 = time.monotonic()
    print(f"[passive] Read-only polling {url} for {args.seconds:.1f}s @ {args.poll_hz:.1f} Hz (zero motor motion)...", flush=True)
    while time.monotonic() - t0 < args.seconds:
        tp = time.perf_counter()
        with urllib.request.urlopen(url, timeout=5.0) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        http_rtt_ms.append((time.perf_counter() - tp) * 1000.0)
        samples.append(data)
        elapsed = time.monotonic() - t0
        sleep_s = interval - (time.perf_counter() - tp)
        if sleep_s > 0 and elapsed < args.seconds:
            time.sleep(min(sleep_s, max(0.0, args.seconds - elapsed)))

    if len(samples) < 2:
        raise RuntimeError("Need at least 2 /api/status snapshots")

    first, last = samples[0], samples[-1]
    dt = max(1e-6, float(last.get("uptime_s", 0.0)) - float(first.get("uptime_s", 0.0)))

    fb_age = [s["feedback_age_ms"] for s in samples if s.get("feedback_age_ms") is not None]
    mcu_period = [s["mcu_period_us"] / 1000.0 for s in samples if s.get("mcu_period_us") is not None]
    mcu_work = [s["mcu_work_us"] / 1000.0 for s in samples if s.get("mcu_work_us") is not None]
    cmd_age = [s["mcu_command_age_us"] / 1000.0 for s in samples if s.get("mcu_command_age_us") is not None and s["mcu_command_age_us"] < 10_000_000]
    servo_wait = [
        s["mcu_runtime"]["servo_wait_us"] / 1000.0
        for s in samples
        if isinstance(s.get("mcu_runtime"), dict) and s["mcu_runtime"].get("servo_wait_us") is not None
    ]
    imu_period = [
        s["mcu_runtime"]["imu_period_us"] / 1000.0
        for s in samples
        if isinstance(s.get("mcu_runtime"), dict) and s["mcu_runtime"].get("imu_period_us")
    ]
    imu_work = [
        s["mcu_runtime"]["imu_work_us"] / 1000.0
        for s in samples
        if isinstance(s.get("mcu_runtime"), dict) and s["mcu_runtime"].get("imu_work_us") is not None
    ]
    volts = [s["voltage_v"] for s in samples if s.get("voltage_v") is not None]

    infer_summary = last.get("inference_ms") or {}
    rx_summary = last.get("receive_interval_ms") or {}

    result = {
        "mode": "passive",
        "url": args.url,
        "duration_s": round(dt, 2),
        "n_polls": len(samples),
        "robot_state": {
            "app_mode": last.get("mode"),
            "motors_enabled_any": any(bool(s.get("enabled")) for s in samples),
            "active_model": last.get("active_model"),
            "imu_ok_all": all(bool(s.get("imu_ok")) for s in samples),
            "servo_count_min": min(len(s.get("servo_ids") or []) for s in samples),
            "voltage_v": summarize(volts),
        },
        "rates_hz": {
            "feedback_hz": round((last.get("received", 0) - first.get("received", 0)) / dt, 2),
            "inference_hz": round((last.get("inferred", 0) - first.get("inferred", 0)) / dt, 2),
            "sent_hz": round((last.get("sent", 0) - first.get("sent", 0)) / dt, 2),
            "mcu_ack_hz": round((last.get("mcu_command_seq", 0) - first.get("mcu_command_seq", 0)) / dt, 2),
        },
        "health_deltas": {
            "sequence_gaps": last.get("sequence_gaps", 0) - first.get("sequence_gaps", 0),
            "loop_missed": last.get("loop_missed", 0) - first.get("loop_missed", 0),
            "bad_frames": last.get("bad_frames", 0) - first.get("bad_frames", 0),
            "mcu_overruns": last.get("mcu_overruns", 0) - first.get("mcu_overruns", 0),
            "mcu_report_drops": last.get("mcu_report_drops", 0) - first.get("mcu_report_drops", 0),
            "mcu_invalid_commands": last.get("mcu_invalid_commands", 0) - first.get("mcu_invalid_commands", 0),
        },
        "measured_hops_ms": {
            "T_50hz_pickup_wait_ms": summarize(fb_age),
            "T_infer_ms_rolling": {k: round(float(v), 3) for k, v in infer_summary.items()},
            "T_rx_interval_ms_rolling": {k: round(float(v), 3) for k, v in rx_summary.items()},
            "T_mcu_period_ms": summarize(mcu_period),
            "T_mcu_work_ms": summarize(mcu_work),
            "T_servo_wait_ms": summarize(servo_wait),
            "T_imu_period_ms": summarize(imu_period),
            "T_imu_work_ms": summarize(imu_work),
            "mcu_command_age_ms_NOT_latency": summarize(cmd_age),
            "http_poll_rtt_ms_observer_only": summarize(http_rtt_ms),
        },
        "not_measurable_in_passive_mode": [
            "T_comm_rtt (Linux->Bridge->STM32->Bridge->Linux round-trip)",
            "T_servo_dead (pure servo internal dead-time after SYNC_WRITE)",
            "T_loop_dead (full closed-loop pure dead-time for sim delay_buffer)",
            "T_track_raw / T_track_ema (target->angle tracking lag)",
        ],
    }
    print_passive_report(result)
    return result


def print_passive_report(r: dict) -> None:
    m = r["measured_hops_ms"]
    print("\n" + "=" * 78)
    print("  XGO Duck Passive Timing Report (READ-ONLY — Zero Motor Motion)")
    print("=" * 78)
    rs = r["robot_state"]
    rt = r["rates_hz"]
    hd = r["health_deltas"]
    print(f"  Robot mode={rs['app_mode']}  enabled_any={rs['motors_enabled_any']}  "
          f"imu_ok_all={rs['imu_ok_all']}  min_servos={rs['servo_count_min']}/15")
    print(f"  Rates : feedback={rt['feedback_hz']:.1f} Hz  inference={rt['inference_hz']:.1f} Hz  "
          f"sent={rt['sent_hz']:.1f} Hz  mcu_ack={rt['mcu_ack_hz']:.1f} Hz")
    print(f"  Health: seq_gaps={hd['sequence_gaps']}  loop_missed={hd['loop_missed']}  "
          f"mcu_overruns={hd['mcu_overruns']}  report_drops={hd['mcu_report_drops']}")
    print("-" * 78)
    print(f"  [Hop B] T_50hz_pickup_wait (feedback_age_ms) : {fmt_stat(m['T_50hz_pickup_wait_ms'])}")
    print("          -> Meaning: 100 Hz RX -> async 50 Hz policy wakeup age (ideal Uniform[0,10] ms).")
    print(f"  [Hop C] T_infer (ONNX rolling window)        : {m['T_infer_ms_rolling']}")
    print("          -> Meaning: Linux CPU ONNX inference + action filter compute time.")
    print(f"  [RX   ] T_rx_interval (Bridge 100 Hz RX)     : {m['T_rx_interval_ms_rolling']}")
    print("          -> Meaning: Inter-packet arrival spacing (ideal 10.0 ms; spikes = Bridge jitter).")
    print(f"  [STM32] T_mcu_work                           : {fmt_stat(m['T_mcu_work_ms'])}")
    print("          -> Meaning: SYNC_WRITE (1.13 ms) + SYNC_READ (0.23 ms + servo_wait) + IMU snapshot.")
    print(f"  [STM32] T_servo_wait                         : {fmt_stat(m['T_servo_wait_ms'])}")
    print("          -> Meaning: 15-servo sequential reply window on 1 Mbps SCS bus.")
    print(f"  [IMU  ] T_imu_period                         : {fmt_stat(m['T_imu_period_ms'])}")
    print(f"  [NOTE ] mcu_command_age_ms (NOT comm delay!) : {fmt_stat(m['mcu_command_age_ms_NOT_latency'])}")
    print("          -> Meaning: Time since STM32 accepted last 50 Hz cmd (alternates ~0/10 ms; NOT latency!).")
    print("-" * 78)
    print("  NOTE: Passive HTTP mode CANNOT measure Bridge RTT, servo dead-time, or tracking lag.")
    print("  Run `--mode bridge-step --i-suspended-the-robot` on UNO Q to measure the full closed loop.")
    print("=" * 78 + "\n")


# ---------------------------------------------------------------------------
# Mode 2: Active Direct-Bridge 100 Hz Step + Sine Benchmark (on UNO Q)
# ---------------------------------------------------------------------------


def _make_builtin_wire():
    """Minimal standalone fallback matching `python/wire.py` ABI 1:1."""
    from types import SimpleNamespace

    STATE = struct.Struct("<4sBBH10I6h45f")
    DIAG = struct.Struct("<4s16I")
    DIAG_V2 = struct.Struct("<4s17I")
    CMD = struct.Struct("<4sIIIBBH15f")
    ALL_MASK = 0x7FFF

    def decode_state(data):
        if not isinstance(data, (bytes, bytearray)) or len(data) < STATE.size:
            raise ValueError("incomplete state")
        x = STATE.unpack_from(data)
        if x[:2] not in ((b"DQS1", 1), (b"DQS2", 2), (b"DQS2", 3)) or (x[3] & ~ALL_MASK):
            raise ValueError("invalid state ABI")
        if not all(math.isfinite(v) for v in x[20:]):
            raise ValueError("non-finite state")
        flags = x[2]
        return SimpleNamespace(
            flags=flags,
            mask=x[3],
            seq=x[4],
            sample_us=x[5],
            imu_us=x[6],
            command_seq=x[7],
            command_age_us=x[8],
            period_us=x[9],
            work_us=x[10],
            overruns=x[11],
            report_drops=x[12],
            invalid_commands=x[13],
            angles=tuple(x[20:35]),
            velocities=tuple(x[35:50]),
            targets=tuple(x[50:65]),
            imu_ok=bool(flags & 1),
            enabled=bool(flags & 2),
        )

    def decode_diagnostics(data):
        if len(data) == DIAG.size and data[:4] == b"DQD1":
            vals = DIAG.unpack(data)
        elif len(data) == DIAG_V2.size and data[:4] == b"DQD2":
            vals = DIAG_V2.unpack(data)
        else:
            raise ValueError("invalid diagnostic ABI")
        names = (
            "bridge_state", "bridge_attempts", "bridge_failures", "notify_drops",
            "imu_seq", "imu_us", "imu_period_us", "imu_work_us", "imu_overruns",
            "imu_errors", "imu_init_attempts", "servo_writes", "servo_reads",
            "servo_wait_us", "reconnects", "bridge_ready_us", "servo_bus_voltage_mv",
        )
        return dict(zip(names, vals[1:]))

    def encode_command(seq, sample_us, mode, targets, ttl_us=0):
        return CMD.pack(b"DQC1", seq & 0xFFFFFFFF, sample_us & 0xFFFFFFFF, ttl_us, mode, 0, 0, *targets)

    return SimpleNamespace(
        DISARM=0,
        ARM=1,
        POLICY=2,
        HOLD=3,
        decode_state=decode_state,
        decode_diagnostics=decode_diagnostics,
        encode_command=encode_command,
    )


def run_bridge_step(args: argparse.Namespace) -> dict:
    if not args.i_suspended_the_robot:
        sys.stderr.write(
            "\n[SAFETY REFUSAL] `--mode bridge-step` actively enables servo torque and moves "
            f"joint ID {args.joint} ({MOTOR_NAMES.get(args.joint, '?')})!\n"
            "  1. Suspend/hold the robot safely in the air with clear joint swing space.\n"
            "  2. Stop the main motion app first so only one Bridge client owns `duck_state`.\n"
            "  3. Re-run with `--i-suspended-the-robot`.\n\n"
        )
        sys.exit(2)

    if args.joint not in MOTOR_IDS:
        raise ValueError(f"Invalid --joint {args.joint}; must be one of {MOTOR_IDS}")

    # Locate wire.py in ../python or /app/python; fall back to built-in identical ABI if standalone.
    script_dir = Path(__file__).resolve().parent
    for cand in (script_dir.parent / "python", Path("/app/python")):
        if (cand / "wire.py").is_file() and str(cand) not in sys.path:
            sys.path.insert(0, str(cand))

    try:
        from arduino.router_bridge import Bridge, DEFAULT_ADDRESS
    except ImportError as exc:
        raise RuntimeError(
            "Could not import `arduino.router_bridge`. "
            "Run `--mode bridge-step` inside the UNO Q robot container."
        ) from exc

    try:
        import wire
    except ImportError:
        wire = _make_builtin_wire()

    joint_id = args.joint
    joint_idx = MOTOR_IDS.index(joint_id)
    safe_lo, safe_hi = SAFE_LIMITS_DEG[joint_id]
    ema_alpha = args.ema_alpha
    if ema_alpha is None:
        ema_alpha = DEFAULT_HEAD_ALPHA if joint_id >= 30 else DEFAULT_LEG_ALPHA

    sock_addr = args.socket or os.environ.get("APP_SOCKET", DEFAULT_ADDRESS)
    bridge = Bridge(sock_addr)

    lock = threading.Lock()
    frames: list[dict] = []
    latest_fb = [None]
    latest_rx_t = [0.0]
    latest_diag: dict = {}
    recording = [False]
    bad_frames = [0]

    def on_state(raw):
        t_rx = time.perf_counter()
        try:
            fb = wire.decode_state(raw)
        except Exception:
            with lock:
                bad_frames[0] += 1
            return
        with lock:
            latest_fb[0] = fb
            latest_rx_t[0] = t_rx
            if recording[0]:
                frames.append(
                    {
                        "t_rx": t_rx,
                        "seq": fb.seq,
                        "sample_us": fb.sample_us,
                        "imu_us": fb.imu_us,
                        "command_seq": fb.command_seq,
                        "command_age_us": fb.command_age_us,
                        "period_us": fb.period_us,
                        "work_us": fb.work_us,
                        "enabled": fb.enabled,
                        "imu_ok": fb.imu_ok,
                        "mask": fb.mask,
                        "angle": float(fb.angles[joint_idx]),
                        "velocity": float(fb.velocities[joint_idx]),
                        "target": float(fb.targets[joint_idx]),
                    }
                )

    def on_diag(raw):
        try:
            d = wire.decode_diagnostics(raw)
        except Exception:
            return
        with lock:
            latest_diag.clear()
            latest_diag.update(d)

    cmd_seq = [100]

    def send_cmd(mode: int, targets_15: list[float], source_us: int) -> tuple[int, float, float]:
        cmd_seq[0] += 1
        s = cmd_seq[0]
        payload = wire.encode_command(s, source_us, mode, targets_15)
        t0 = time.perf_counter()
        bridge.notify("duck_command", payload)
        t1 = time.perf_counter()
        return s, t0, t1

    def disarm_safe(targets_15: list[float]) -> None:
        for _ in range(5):
            try:
                with lock:
                    fb = latest_fb[0]
                src_us = fb.sample_us if fb is not None else 0
                send_cmd(wire.DISARM, targets_15, src_us)
            except Exception:
                pass
            time.sleep(0.02)

    bridge.provide("duck_state", on_state)
    bridge.provide("duck_diagnostics", on_diag)
    print(f"[bridge-step] Connecting to Arduino Bridge at {sock_addr} ...", flush=True)
    if bridge.connect(timeout=3.0) is False:
        raise RuntimeError(f"Failed to connect to Arduino Router Bridge at {sock_addr}")

    q_init = [0.0] * 15
    try:
        # Wait for steady 100 Hz feedback
        deadline = time.perf_counter() + 4.0
        while time.perf_counter() < deadline:
            with lock:
                fb = latest_fb[0]
                diag = dict(latest_diag)
            if fb is not None:
                break
            time.sleep(0.02)
        if latest_fb[0] is None:
            raise RuntimeError(
                "No `duck_state` received within 4 s. Make sure the main motion container "
                "is stopped (`docker stop unoq-main-1`) so it isn't conflicting on Bridge routes."
            )
        time.sleep(0.35)
        with lock:
            fb0 = latest_fb[0]
            diag0 = dict(latest_diag)

        # Pre-flight safety checks
        if not fb0.imu_ok:
            raise RuntimeError("Pre-flight failed: STM32 reports imu_ok=False (cannot ARM safely).")
        if not (fb0.mask & (1 << joint_idx)):
            raise RuntimeError(f"Pre-flight failed: target joint ID {joint_id} is offline (mask=0x{fb0.mask:04x}).")
        bus_mv = diag0.get("servo_bus_voltage_mv")
        if bus_mv and bus_mv < MIN_SAFE_BUS_MV:
            raise RuntimeError(
                f"Pre-flight failed: servo bus voltage {bus_mv/1000:.2f}V < {MIN_SAFE_BUS_MV/1000:.2f}V."
            )

        q_init = [float(a) for a in fb0.angles]
        q_cur = q_init[joint_idx]

        # Choose safe step endpoints [q_lo, q_hi] around current angle strictly inside SAFE_LIMITS_DEG
        step_deg = abs(float(args.step_deg))
        sine_amp = abs(float(args.sine_amp))
        max_span = max(step_deg, 2.0 * sine_amp)
        if max_span > (safe_hi - safe_lo - 4.0):
            raise ValueError(
                f"Requested swing ({max_span:.1f} deg) exceeds safe range [{safe_lo}, {safe_hi}] "
                f"for joint {joint_id} ({MOTOR_NAMES[joint_id]})."
            )
        # Center a safe window close to current angle
        q_mid = max(safe_lo + max_span / 2.0 + 2.0, min(safe_hi - max_span / 2.0 - 2.0, q_cur))
        q_a = q_mid - step_deg / 2.0
        q_b = q_mid + step_deg / 2.0
        assert safe_lo <= q_a <= safe_hi and safe_lo <= q_b <= safe_hi

        print(
            f"[bridge-step] Target joint ID {joint_id} ({MOTOR_NAMES[joint_id]}): "
            f"current={q_cur:.1f} deg, safe=[{safe_lo:.0f}, {safe_hi:.0f}] deg, "
            f"step=[{q_a:.1f} <-> {q_b:.1f}] deg ({step_deg:.1f} deg), "
            f"sine=±{sine_amp:.1f} deg @ {args.sine_hz:.2f} Hz (EMA alpha={ema_alpha:.2f}), "
            f"bus={bus_mv/1000:.2f}V" if bus_mv else
            f"[bridge-step] Target joint ID {joint_id} ({MOTOR_NAMES[joint_id]}): "
            f"step=[{q_a:.1f} <-> {q_b:.1f}] deg, sine=±{sine_amp:.1f} deg @ {args.sine_hz:.2f} Hz",
            flush=True,
        )

        # Ensure command_seq starts strictly above STM32's accepted command_seq
        cmd_seq[0] = (fb0.command_seq + 10) & 0xFFFFFFFF

        def check_health() -> object:
            with lock:
                fb = latest_fb[0]
                age = time.perf_counter() - latest_rx_t[0]
            if fb is None or age > 0.15:
                raise RuntimeError(f"STM32 duck_state stalled ({age*1000:.1f} ms)")
            if not (fb.mask & (1 << joint_idx)):
                raise RuntimeError(f"Target joint ID {joint_id} dropped offline during test")
            return fb

        # Phase 0: ARM at current angles, then ramp smoothly to q_a and settle
        print("[bridge-step] Phase 0: Arming and settling at start pose...", flush=True)
        targets = list(q_init)
        for _ in range(5):
            fb = check_health()
            send_cmd(wire.ARM, targets, fb.sample_us)
            time.sleep(0.02)
            with lock:
                if latest_fb[0] and latest_fb[0].enabled:
                    break
        fb = check_health()
        if not fb.enabled:
            raise RuntimeError("STM32 refused ARM (check IMU, bridge readiness, or hardware safety).")

        # Smooth 0.4 s ramp from q_cur to q_a
        n_ramp = 20
        for r_i in range(1, n_ramp + 1):
            fb = check_health()
            targets[joint_idx] = q_cur + (q_a - q_cur) * (r_i / n_ramp)
            send_cmd(wire.POLICY, targets, fb.sample_us)
            time.sleep(0.02)
        # Hold q_a for 0.45 s to settle completely
        t_hold = time.perf_counter() + 0.45
        while time.perf_counter() < t_hold:
            fb = check_health()
            targets[joint_idx] = q_a
            send_cmd(wire.POLICY, targets, fb.sample_us)
            time.sleep(0.02)

        # Start 100 Hz recording
        with lock:
            frames.clear()
            recording[0] = True

        # Phase 1: N unsynchronized 50 Hz square-wave steps with stratified phase across [0, 10 ms)
        rng = random.Random(42)
        step_events: list[dict] = []
        n_steps = int(args.repeats)
        hold_s = float(args.step_hold_s)
        phase_schedule_s = [((k + rng.random()) / max(1, n_steps)) * 0.010 for k in range(n_steps)]
        rng.shuffle(phase_schedule_s)
        print(f"[bridge-step] Phase 1: Running {n_steps} unsynchronized ±{step_deg:.1f} deg steps...", flush=True)
        cur_target = q_a
        for s_idx in range(n_steps):
            next_target = q_b if (s_idx % 2 == 0) else q_a
            # Stratified sub-tick phase across [0, 10 ms) relative to last RX to match real async 50 Hz loop
            phase_delay_s = phase_schedule_s[s_idx]
            time.sleep(phase_delay_s)
            with lock:
                fb = latest_fb[0]
                rx_t = latest_rx_t[0]
            if fb is None or not fb.enabled:
                raise RuntimeError("Torque dropped unexpectedly during step test")
            targets[joint_idx] = next_target
            pickup_phase_ms = (time.perf_counter() - rx_t) * 1000.0
            cseq, t_tx, t_tx_after = send_cmd(wire.POLICY, targets, fb.sample_us)
            step_events.append(
                {
                    "cmd_seq": cseq,
                    "t_tx": t_tx,
                    "t_tx_after": t_tx_after,
                    "pickup_phase_ms": pickup_phase_ms,
                    "q_from": cur_target,
                    "q_to": next_target,
                }
            )
            cur_target = next_target

            # Keep streaming at 50 Hz during hold_s (matching real runtime!)
            t_end = t_tx + hold_s
            next_tick = t_tx + 0.02
            while time.perf_counter() < t_end:
                sleep_s = next_tick - time.perf_counter()
                if sleep_s > 0:
                    time.sleep(sleep_s)
                fb = check_health()
                if not fb.enabled:
                    raise RuntimeError("Torque dropped during step hold")
                send_cmd(wire.POLICY, targets, fb.sample_us)
                next_tick += 0.02

        # Helper to run 50 Hz sine wave (raw or with exact policy.py EMA)
        def run_sine_phase(label: str, alpha: float, duration_s: float) -> dict:
            print(f"[bridge-step] {label}: {args.sine_hz:.2f} Hz ±{sine_amp:.1f} deg (EMA alpha={alpha:.2f}) for {duration_s:.1f}s...", flush=True)
            # Move smoothly to q_mid first
            fb = check_health()
            q_start = targets[joint_idx]
            for r_i in range(1, 16):
                fb = check_health()
                targets[joint_idx] = q_start + (q_mid - q_start) * (r_i / 15.0)
                send_cmd(wire.POLICY, targets, fb.sample_us)
                time.sleep(0.02)
            time.sleep(0.20)

            t_start = time.perf_counter()
            filt_val = q_mid
            cmds = []
            k = 0
            while True:
                t_now = time.perf_counter()
                elapsed = t_now - t_start
                if elapsed >= duration_s:
                    break
                fb = check_health()
                if not fb.enabled:
                    raise RuntimeError(f"Torque dropped during {label}")
                q_raw = q_mid + sine_amp * math.sin(2.0 * math.pi * args.sine_hz * elapsed)
                # Exact policy.py EMA: filt = alpha * filt + (1 - alpha) * raw
                filt_val = alpha * filt_val + (1.0 - alpha) * q_raw
                q_sent = max(safe_lo, min(safe_hi, filt_val))
                targets[joint_idx] = q_sent
                cseq, t_tx, _ = send_cmd(wire.POLICY, targets, fb.sample_us)
                cmds.append({"cmd_seq": cseq, "t_tx": t_tx, "q_raw": q_raw, "q_sent": q_sent})
                k += 1
                next_t = t_start + k * 0.02
                rem = next_t - time.perf_counter()
                if rem > 0:
                    time.sleep(rem)
            t_end = time.perf_counter()
            return {
                "freq_hz": float(args.sine_hz),
                "ema_alpha": float(alpha),
                "t_start": t_start,
                "t_end": t_end,
                "trim_s": min(1.0, duration_s * 0.25),
                "commands": cmds,
            }

        # Phase 2 & 3: Sine sweeps (Raw EMA=0 vs Runtime EMA)
        sine_raw = run_sine_phase("Phase 2 (Sine Raw, EMA=0)", 0.0, float(args.sine_seconds))
        sine_ema = run_sine_phase(f"Phase 3 (Sine + Runtime EMA={ema_alpha:.2f})", ema_alpha, float(args.sine_seconds))

        # Return gently to initial angle before disarming
        q_cur_tgt = targets[joint_idx]
        for r_i in range(1, 16):
            fb = check_health()
            targets[joint_idx] = q_cur_tgt + (q_init[joint_idx] - q_cur_tgt) * (r_i / 15.0)
            send_cmd(wire.POLICY, targets, fb.sample_us)
            time.sleep(0.02)

        with lock:
            recording[0] = False
            diag_end = dict(latest_diag)
            captured_frames = list(frames)

    finally:
        print("[bridge-step] Disarming motors safely...", flush=True)
        disarm_safe(q_init)
        try:
            bridge.disconnect()
        except Exception:
            pass

    report = analyze_bridge_experiment(
        joint_id=joint_id,
        frames=captured_frames,
        step_events=step_events,
        sine_raw=sine_raw,
        sine_ema=sine_ema,
        infer_ms_assumed=float(args.infer_ms),
        diag_servo_wait_us=diag_end.get("servo_wait_us"),
    )
    report["mode"] = "bridge-step"
    report["diagnostics_snapshot"] = diag_end
    report["bad_frames"] = bad_frames[0]
    print_active_report(report)
    if args.save_raw:
        report["raw_frames"] = captured_frames
        report["raw_step_events"] = step_events
    return report


def print_active_report(r: dict, title: str = "XGO Duck Active 100 Hz Bridge Latency Report") -> None:
    tel = r["telemetry_ms"]
    st = r["step_latency_ms"]
    sn = r["sine_tracking"]
    bd = r["closed_loop_budget"]

    print("\n" + "=" * 84)
    print(f"  {title}")
    print(f"  Joint: ID {r['joint_id']} ({r['joint_name']}) | Frames: {r['n_frames']} | Steps: {r['n_steps']} | SeqGaps: {r['seq_gaps']}")
    print("=" * 84)

    print("\n[1] SINGLE-HOP & COMMUNICATION TIMING (Raw Measured Components)")
    print(f"  T_mcu_work            : {fmt_stat(tel['mcu_work_ms'])}")
    print(f"  T_rx_interval (100Hz) : {fmt_stat(tel['rx_interval_ms'])}")
    print(f"  T_imu_age_at_mcu      : {fmt_stat(tel['imu_age_at_mcu_ms'])}")
    print(f"  T_bridge_notify_call  : {fmt_stat(tel['bridge_notify_call_ms'])}")
    print(f"  T_comm_rtt            : {fmt_stat(st['T_comm_rtt_ms'])}")
    print("    -> Exact definition: Linux `bridge.notify(seq=S)` -> first `duck_state(command_seq>=S)`.")
    print("    -> Includes: Bridge TX + STM32 100 Hz tick wait (avg 5 ms) + MCU work (~4 ms) + Bridge RX.")
    print("    -> Excludes: Servo physical motion, 50 Hz pickup wait, ONNX inference, EMA.")

    print("\n[2] PURE SERVO DEAD-TIME AFTER STM32 SYNC_WRITE COMPLETES (STM32 Hardware Clock)")
    print(f"  T_servo_dead (DC-onset fit, PRIMARY)  : {fmt_stat(st['T_servo_dead_dc_onset_ms'])}")
    print(f"  T_servo_dead (Quadratic sqrt, check)  : {fmt_stat(st['T_servo_dead_quad_ms'])}")
    print(f"  T_servo_thresh >= 0.5 deg (upper bnd) : {fmt_stat(st['T_servo_thresh_0p5deg_ms'])}")
    print(f"  T_servo_thresh >= 1.0 deg (upper bnd) : {fmt_stat(st['T_servo_thresh_1p0deg_ms'])}")
    print("    -> Exact definition: From end of 113-byte SYNC_WRITE @ 1 Mbps (`t_tick_start + 1.13 ms`)")
    print("       to physical shaft acceleration onset (removes motor inertia/back-EMF ramp!).")
    print("    -> Directly comparable to `1910_m6.json` `command_delay = 6.0 ms`.")

    print("\n  Raw Tick-by-Tick Signed Displacement Profile after SYNC_WRITE End:")
    for row in st["tick_profile_after_sync_write_end"][:6]:
        print(
            f"    tick +{row['tick_offset']} (~{row['approx_ms_after_sync_write_end']:5.1f} ms): "
            f"disp P50={row['disp_deg_p50']:6.2f} deg (mean={row['disp_deg_mean']:6.2f} deg)  "
            f">=0.3deg: {row['pct_moved_ge_0p3deg']:5.1f}%  >=1.0deg: {row['pct_moved_ge_1p0deg']:5.1f}% (n={row['n']})"
        )

    print("\n[3] MOTOR MECHANICAL TRACKING SPEED (Already Simulated by BAM — Do NOT Add to Delay Buffer!)")
    print(f"  t10% (from SYNC_WRITE end) : {fmt_stat(st['T_mech_t10_ms'])}")
    print(f"  t50% (from SYNC_WRITE end) : {fmt_stat(st['T_mech_t50_ms'])}")
    print(f"  t90% (from SYNC_WRITE end) : {fmt_stat(st['T_mech_t90_ms'])}")
    print(f"  Rise time 10% -> 90%       : {fmt_stat(st['T_mech_rise_10_90_ms'])}")

    if sn["raw_no_ema"] or sn["with_runtime_ema"]:
        print("\n[4] END-TO-END SINE TRACKING LAG (Includes Transport + Servo Dead + Motor Dynamics [+ EMA])")
        if sn["raw_no_ema"]:
            sr = sn["raw_no_ema"]
            print(
                f"  Raw Sine ({sr['freq_hz']:.2f} Hz, EMA=0):  "
                f"cmd->echo={sr['phase_lag_sent_to_echo_ms']:.1f} ms | "
                f"echo->angle={sr['phase_lag_echo_to_actual_ms']:.1f} ms | "
                f"TOTAL cmd->angle={sr['phase_lag_raw_to_actual_ms']:.1f} ms "
                f"(gain={sr['gain_actual_over_raw']}, R2={sr['r2_actual']})"
            )
        if sn["with_runtime_ema"]:
            se = sn["with_runtime_ema"]
            print(
                f"  EMA Sine ({se['freq_hz']:.2f} Hz, a={se['ema_alpha']:.2f}): "
                f"EMA-only={se['phase_lag_ema_only_ms']:.1f} ms | "
                f"echo->angle={se['phase_lag_echo_to_actual_ms']:.1f} ms | "
                f"TOTAL raw->angle={se['phase_lag_raw_to_actual_ms']:.1f} ms "
                f"(gain={se['gain_actual_over_raw']}, R2={se['r2_actual']})"
            )
        if sn["ema_added_lag_measured_ms"] is not None:
            print(
                f"  Isolated EMA phase lag     : measured = +{sn['ema_added_lag_measured_ms']:.2f} ms  "
                f"(exact theory = +{sn['ema_added_lag_theory_ms']:.2f} ms)"
            )
        print("    -> Note: 50 Hz command stream holds each command across two 100 Hz ticks (+5 ms ZOH on `cmd->echo`).")
        print("    -> WARNING: Do NOT plug `TOTAL cmd->angle` into simulation delay_buffer!")

    print("\n" + "-" * 84)
    print("[5] PURE CLOSED-LOOP TRANSPORT DEAD-TIME (`T_loop_dead`) — EXACT VALUE FOR SIMULATION")
    print("-" * 84)
    print(
        f"  Formula: (T_comm_rtt - read_slot[{bd['T_read_slot_ms']:.2f}ms] + SYNC_WRITE[{bd['T_sync_write_wire_ms']:.2f}ms])"
        f" + T_50hz_wait[{bd['T_50hz_wait_ms']['mean']:.2f}ms] + T_infer[{bd['T_infer_ms_used']:.2f}ms] + T_servo_dead"
    )
    print(f"  >>> T_loop_dead P50          : {bd['T_loop_dead_p50_ms']} ms")
    print(f"  >>> T_loop_dead Mean         : {bd['T_loop_dead_mean_ms']} ms")
    print(f"  >>> T_loop_dead P90 (RSS)    : {bd['T_loop_dead_p90_rss_ms']} ms   (additive worst-case P90: {bd['T_loop_dead_p90_additive_ms']} ms)")
    if bd["sim_mapping"]:
        sm = bd["sim_mapping"]
        oa = sm["option_a_all_in_bam_5ms_steps"]
        ob = sm["option_b_split_bam_plus_obs_lag"]
        print(f"\n  MuJoCo / mjlab Simulation Mapping (physics dt=5 ms, ctrl dt=20 ms):")
        print(f"    Option A (all pure dead-time in BamActuator): delay_min_lag={oa['bam_delay_min_lag']}, delay_max_lag={oa['bam_delay_max_lag']} ({oa['bam_delay_ms'][0]}–{oa['bam_delay_ms'][1]} ms)")
        print(f"    Option B (with IMU obs_lag 0..1 ctrl step)  : delay_min_lag={ob['bam_delay_min_lag']}, delay_max_lag={ob['bam_delay_max_lag']} ({ob['bam_delay_ms'][0]}–{ob['bam_delay_ms'][1]} ms) + IMU obs lag 0..1")
        print(f"    CAUTION: {sm['do_not_double_count']}")
    print("=" * 84 + "\n")


# ---------------------------------------------------------------------------
# Mode 3: Offline Log Analyzer (`samples.jsonl` and `servo-feedback.log`)
# ---------------------------------------------------------------------------


def _analyze_samples_jsonl(path: Path) -> dict:
    rows = []
    with path.open("r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    if not rows:
        raise RuntimeError(f"No JSON rows found in {path}")

    # Collect enabled contiguous segments (gap < 0.25 s)
    fb_age_all = [r["feedback_age_ms"] for r in rows if r.get("feedback_age_ms") is not None]
    fb_age_en = [r["feedback_age_ms"] for r in rows if r.get("enabled") and r.get("feedback_age_ms") is not None]
    sample_dt_ms = [
        (rows[i]["t"] - rows[i - 1]["t"]) * 1000.0
        for i in range(1, len(rows))
        if rows[i].get("t") is not None and rows[i - 1].get("t") is not None and 0 < (rows[i]["t"] - rows[i - 1]["t"]) < 1.0
    ]

    segments: list[list[dict]] = []
    cur: list[dict] = []
    for r in rows:
        ok = (
            bool(r.get("enabled"))
            and r.get("t") is not None
            and isinstance(r.get("angles"), list)
            and isinstance(r.get("targets"), list)
            and isinstance(r.get("policy_targets"), list)
            and len(r["angles"]) == 15
        )
        if not ok:
            if len(cur) >= 30:
                segments.append(cur)
            cur = []
            continue
        if cur and (r["t"] - cur[-1]["t"]) > 0.25:
            if len(cur) >= 30:
                segments.append(cur)
            cur = []
        cur.append(r)
    if len(cur) >= 30:
        segments.append(cur)

    xc_pol_echo = []
    xc_echo_act = []
    xc_pol_act = []
    per_joint_summary = []

    for seg in segments:
        ts = [r["t"] for r in seg]
        for j_idx in range(14):  # exclude mouth (14)
            pol = [r["policy_targets"][j_idx] for r in seg]
            echo = [r["targets"][j_idx] for r in seg]
            act = [r["angles"][j_idx] for r in seg]
            if statistics.pstdev(pol) < 3.5 or statistics.pstdev(act) < 2.5:
                continue
            l_pe, r_pe = xcorr_lag_ms(ts, pol, ts, echo, dt_ms=2.0, min_lag_ms=-10.0, max_lag_ms=80.0)
            l_ea, r_ea = xcorr_lag_ms(ts, echo, ts, act, dt_ms=2.0, min_lag_ms=0.0, max_lag_ms=200.0)
            l_pa, r_pa = xcorr_lag_ms(ts, pol, ts, act, dt_ms=2.0, min_lag_ms=0.0, max_lag_ms=220.0)
            if l_pe is not None and r_pe >= 0.80:
                xc_pol_echo.append(l_pe)
            if l_ea is not None and r_ea >= 0.70:
                xc_echo_act.append(l_ea)
            if l_pa is not None and r_pa >= 0.70:
                xc_pol_act.append(l_pa)
                per_joint_summary.append(
                    {
                        "joint_id": MOTOR_IDS[j_idx],
                        "joint_name": MOTOR_NAMES[MOTOR_IDS[j_idx]],
                        "pol_to_echo_ms": l_pe,
                        "echo_to_angle_ms": l_ea,
                        "pol_to_angle_ms": l_pa,
                        "r_pol_angle": r_pa,
                    }
                )

    result = {
        "mode": "offline-log",
        "log_type": "samples.jsonl",
        "path": str(path),
        "n_rows": len(rows),
        "n_enabled_rows": sum(1 for r in rows if r.get("enabled")),
        "n_enabled_segments": len(segments),
        "observer_poll_dt_ms": summarize(sample_dt_ms),
        "T_50hz_pickup_wait_all_ms": summarize(fb_age_all),
        "T_50hz_pickup_wait_enabled_ms": summarize(fb_age_en),
        "xcorr_policy_targets_to_mcu_echo_ms": summarize(xc_pol_echo),
        "xcorr_mcu_echo_to_actual_angle_ms": summarize(xc_echo_act),
        "xcorr_policy_targets_to_actual_angle_ms": summarize(xc_pol_act),
        "samples_per_joint_segment": per_joint_summary[:30],
    }

    print("\n" + "=" * 84)
    print(f"  XGO Duck Offline Log Latency Report (`samples.jsonl`)")
    print(f"  File: {path.name}  (rows={result['n_rows']}, enabled={result['n_enabled_rows']}, segments={len(segments)})")
    print("=" * 84)
    print(f"  Observer HTTP poll spacing              : {fmt_stat(result['observer_poll_dt_ms'])}")
    print(f"  [Hop B] feedback_age_ms (enabled)       : {fmt_stat(result['T_50hz_pickup_wait_enabled_ms'])}")
    print("          -> Meaning: Age of latest 100 Hz STM32 packet at async poll (matches 50 Hz pickup wait).")
    print(f"  [Comm ] XCORR(policy_targets -> echo)   : {fmt_stat(result['xcorr_policy_targets_to_mcu_echo_ms'])}")
    print("          -> Meaning: Linux `last_action` -> STM32 echo `fb.targets` (~T_comm_rtt, pure transport!).")
    print(f"  [Motor] XCORR(mcu_echo -> actual_angle) : {fmt_stat(result['xcorr_mcu_echo_to_actual_angle_ms'])}")
    print("          -> Meaning: STM32 target -> physical angle (T_servo_dead + BAM motor inertia/PD/friction!).")
    print(f"  [Total] XCORR(policy_targets -> angle)  : {fmt_stat(result['xcorr_policy_targets_to_actual_angle_ms'])}")
    print("          -> Meaning: Total target->angle tracking lag (transport + servo dead + motor dynamics).")
    print("          -> WARNING: Already includes motor dynamics (~50-80 ms); do NOT put this in sim delay_buffer!")
    print("=" * 84 + "\n")
    return result


def _analyze_servo_feedback_log(path: Path) -> dict:
    # Deduplicate 100 Hz history frames by (motor_id, seq) across all events
    per_motor: dict[int, dict[int, tuple[float, float, float | None, bool]]] = defaultdict(dict)
    infer_max_list = []
    rx_max_list = []
    n_lines = 0
    n_events_with_hist = 0

    with path.open("r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            line = line.strip()
            if not line or not line.startswith("{"):
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            n_lines += 1
            if ev.get("infer_ms_recent_max") is not None:
                infer_max_list.append(float(ev["infer_ms_recent_max"]))
            if ev.get("rx_ms_recent_max") is not None:
                rx_max_list.append(float(ev["rx_ms_recent_max"]))
            hist = ev.get("history_by_id")
            if not isinstance(hist, dict) or not hist:
                continue
            n_events_with_hist += 1
            enabled = bool(ev.get("torque_enabled", False))
            for mid_s, rows in hist.items():
                try:
                    mid = int(mid_s)
                except ValueError:
                    continue
                if mid not in MOTOR_IDS:
                    continue
                for row in rows:
                    if not isinstance(row, list) or len(row) < 5:
                        continue
                    _, seq, tgt, act, vel = row[0], int(row[1]), row[2], row[3], row[4]
                    if tgt is None or act is None:
                        continue
                    per_motor[mid][seq] = (float(tgt), float(act), None if vel is None else float(vel), enabled)

    # Extract contiguous 100 Hz runs (seq step == 1) and detect clean step onsets + XCORR
    dead_dc_onset_list = []
    dead_quad_list = []
    thresh_0p5_list = []
    thresh_1p0_list = []
    xc_echo_act = []
    tick_disp: dict[int, list[float]] = defaultdict(list)
    n_steps_found = 0

    for mid, seq_map in sorted(per_motor.items()):
        j_idx = MOTOR_IDS.index(mid)
        # Approximate read slot minus SYNC_WRITE end (~2.3 ms average across 15 servos)
        read_after_write_ms = (estimate_read_slot_us(4000.0, j_idx, 2600.0) - SCS_SYNC_WRITE_US) / 1000.0
        seqs = sorted(seq_map.keys())
        # Split into contiguous seq runs
        runs: list[list[int]] = []
        cur: list[int] = []
        for s in seqs:
            if cur and s != cur[-1] + 1:
                if len(cur) >= 12:
                    runs.append(cur)
                cur = []
            cur.append(s)
        if len(cur) >= 12:
            runs.append(cur)

        for run in runs:
            tgts = [seq_map[s][0] for s in run]
            acts = [seq_map[s][1] for s in run]
            vels = [seq_map[s][2] for s in run]
            ts_s = [i * 0.01 for i in range(len(run))]

            # XCORR on active segments
            if len(run) >= 25 and statistics.pstdev(tgts) >= 4.0 and statistics.pstdev(acts) >= 2.0:
                lag, rval = xcorr_lag_ms(ts_s, tgts, ts_s, acts, dt_ms=1.0, min_lag_ms=0.0, max_lag_ms=160.0)
                if lag is not None and rval >= 0.70:
                    xc_echo_act.append(lag)

            # Detect sharp target steps from calm, torque-enabled state (|vel| <= 15 deg/s, |d_tgt| >= 12 deg)
            i = 3
            while i < len(run) - 6:
                if not all(seq_map[s][3] for s in run[i : i + 5]):
                    i += 1
                    continue
                pre_v = [abs(v) for v in vels[i - 2 : i] if v is not None]
                d_tgt = tgts[i] - tgts[i - 1]
                pre_tgt_span = max(tgts[i - 3 : i]) - min(tgts[i - 3 : i])
                if pre_v and max(pre_v) <= 15.0 and pre_tgt_span <= 3.0 and abs(d_tgt) >= 12.0:
                    sgn = 1.0 if d_tgt > 0 else -1.0
                    q_base = statistics.mean(acts[i - 2 : i])
                    ts_ms = []
                    disps = []
                    for k in range(0, min(25, len(run) - i)):
                        # Stop if target reverses significantly
                        if k > 0 and sgn * (tgts[i + k] - tgts[i - 1]) < 0.5 * abs(d_tgt):
                            break
                        t_k = k * 10.0 + read_after_write_ms
                        d_k = sgn * (acts[i + k] - q_base)
                        ts_ms.append(t_k)
                        disps.append(d_k)
                    if len(ts_ms) >= 5 and max(disps) >= 3.0:
                        n_steps_found += 1
                        for k in range(min(6, len(disps))):
                            tick_disp[k].append(disps[k])
                        fit = fit_servo_dead_time_step(ts_ms, disps, abs(d_tgt))
                        if fit["dead_dc_onset_ms"] is not None:
                            dead_dc_onset_list.append(fit["dead_dc_onset_ms"])
                        if fit["dead_quad_ms"] is not None:
                            dead_quad_list.append(fit["dead_quad_ms"])
                        if fit["thresh_0p5deg_ms"] is not None:
                            thresh_0p5_list.append(fit["thresh_0p5deg_ms"])
                        if fit["thresh_1p0deg_ms"] is not None:
                            thresh_1p0_list.append(fit["thresh_1p0deg_ms"])
                        i += 6
                        continue
                i += 1

    tick_rows = []
    for k in sorted(tick_disp.keys()):
        vals = tick_disp[k]
        st = summarize(vals)
        tick_rows.append(
            {
                "tick_offset": k,
                "approx_ms_after_sync_write_end": round(k * 10.0 + 2.3, 1),
                "disp_deg_p50": st["p50"] if st else None,
                "pct_ge_0p3deg": round(100.0 * sum(1 for v in vals if v >= 0.3) / len(vals), 1),
                "n": len(vals),
            }
        )

    result = {
        "mode": "offline-log",
        "log_type": "servo-feedback.log",
        "path": str(path),
        "n_events": n_lines,
        "n_events_with_100hz_history": n_events_with_hist,
        "n_clean_steps_found": n_steps_found,
        "infer_ms_recent_max": summarize(infer_max_list),
        "rx_ms_recent_max": summarize(rx_max_list),
        "T_servo_dead_dc_onset_ms": summarize(dead_dc_onset_list),
        "T_servo_dead_quad_ms": summarize(dead_quad_list),
        "T_servo_thresh_0p5deg_ms": summarize(thresh_0p5_list),
        "T_servo_thresh_1p0deg_ms": summarize(thresh_1p0_list),
        "xcorr_mcu_echo_to_actual_angle_ms": summarize(xc_echo_act),
        "tick_profile_after_sync_write_end": tick_rows,
    }

    print("\n" + "=" * 84)
    print(f"  XGO Duck Offline Log Latency Report (`servo-feedback.log` 100 Hz History)")
    print(f"  File: {path.name}  (events={n_lines}, with_100hz_history={n_events_with_hist}, clean_steps={n_steps_found})")
    print("=" * 84)
    if result["infer_ms_recent_max"]:
        print(f"  [Hop C] infer_ms_recent_max             : {fmt_stat(result['infer_ms_recent_max'])}")
    if result["rx_ms_recent_max"]:
        print(f"  [RX   ] rx_ms_recent_max                : {fmt_stat(result['rx_ms_recent_max'])}")
    print(f"  [Servo] T_servo_dead (DC-onset fit)     : {fmt_stat(result['T_servo_dead_dc_onset_ms'])}")
    print(f"  [Servo] T_servo_dead (quadratic check)  : {fmt_stat(result['T_servo_dead_quad_ms'])}")
    print(f"  [Servo] T_servo_thresh >= 0.5 deg       : {fmt_stat(result['T_servo_thresh_0p5deg_ms'])}")
    print(f"  [Servo] T_servo_thresh >= 1.0 deg       : {fmt_stat(result['T_servo_thresh_1p0deg_ms'])}")
    print(f"  [Motor] XCORR(mcu_echo -> actual_angle) : {fmt_stat(result['xcorr_mcu_echo_to_actual_angle_ms'])}")
    if tick_rows:
        print("\n  Raw 100 Hz Tick Displacement Profile after SYNC_WRITE End (on clean >=12 deg steps):")
        for row in tick_rows:
            print(
                f"    tick +{row['tick_offset']} (~{row['approx_ms_after_sync_write_end']:4.1f} ms): "
                f"disp P50={row['disp_deg_p50']:6.2f} deg  >=0.3deg: {row['pct_ge_0p3deg']:5.1f}% (n={row['n']})"
            )
    print("  NOTE: `servo-feedback.log` has STM32 `targets` & `angles` at 100 Hz, NOT Linux TX timestamps;")
    print("        it measures servo dead-time & motor tracking lag, NOT Linux<->STM32 `T_comm_rtt`.")
    print("=" * 84 + "\n")
    return result


def run_offline_log(args: argparse.Namespace) -> dict:
    path = Path(args.log).expanduser().resolve()
    if not path.is_file():
        raise FileNotFoundError(f"Log file not found: {path}")
    # Auto-detect format from first valid JSON line
    first_obj = None
    with path.open("r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            s = line.strip()
            if s.startswith("{"):
                try:
                    first_obj = json.loads(s)
                    break
                except json.JSONDecodeError:
                    continue
    if first_obj is None:
        raise RuntimeError(f"Could not parse any JSON line in {path}")
    if "policy_targets" in first_obj or ("angles" in first_obj and "targets" in first_obj):
        return _analyze_samples_jsonl(path)
    return _analyze_servo_feedback_log(path)


# ---------------------------------------------------------------------------
# Mode 4: Built-In Synthetic Ground-Truth Verification (`--mode self-test`)
# ---------------------------------------------------------------------------


def run_self_test(_args: argparse.Namespace) -> dict:
    """Simulate a physically realistic STM32 + Bridge + 2nd-order servo plant with
    KNOWN exact ground-truth delays and assert < 1.2 ms recovery accuracy."""
    rng = random.Random(2026)

    # Known ground truth (ms)
    gt_bridge_down_ms = 2.5
    gt_bridge_up_ms = 3.5
    gt_servo_wait_ms = 2.8
    gt_mcu_work_ms = (SCS_SYNC_WRITE_US + SCS_SYNC_READ_TX_US + MCU_PRE_POST_OVERHEAD_US) / 1000.0 + gt_servo_wait_ms
    gt_servo_dead_ms = 6.5
    gt_infer_ms = 3.2
    gt_ema_alpha = 0.35
    joint_id = 32
    joint_idx = MOTOR_IDS.index(joint_id)
    gt_read_slot_ms = estimate_read_slot_us(gt_mcu_work_ms * 1000.0, joint_idx, gt_servo_wait_ms * 1000.0) / 1000.0
    gt_post_read_ms = gt_mcu_work_ms - gt_read_slot_ms

    # Exact theoretical ground-truth totals
    gt_comm_rtt_mean_ms = gt_bridge_down_ms + 5.0 + gt_mcu_work_ms + gt_bridge_up_ms
    gt_loop_dead_mean_ms = (
        gt_post_read_ms
        + gt_bridge_up_ms
        + 5.0  # 50 Hz async pickup wait mean
        + gt_infer_ms
        + gt_bridge_down_ms
        + 5.0  # 100 Hz STM32 tick queue mean
        + (SCS_SYNC_WRITE_US / 1000.0)
        + gt_servo_dead_ms
    )

    # Total simulated duration (seconds)
    total_s = 22.0

    # Build command schedule (16 steps with stratified sub-tick phase + 5s raw sine + 5s EMA sine)
    commands: list[tuple[float, int, float]] = []  # (t_tx, seq, q_target)
    step_events = []
    seq = 1
    t = 0.5
    q_cur = 0.0
    st_phases = [((i + rng.random()) / 16.0) * 0.010 for i in range(16)]
    rng.shuffle(st_phases)
    for i in range(16):
        q_next = 20.0 if (i % 2 == 0) else 0.0
        # Stratified uniform phase across 10 ms STM32 tick
        t_tx = t + st_phases[i]
        pickup_ms = st_phases[i] * 1000.0
        seq += 1
        commands.append((t_tx, seq, q_next))
        step_events.append(
            {
                "cmd_seq": seq,
                "t_tx": t_tx,
                "t_tx_after": t_tx + 0.00025,
                "pickup_phase_ms": pickup_ms,
                "q_from": q_cur,
                "q_to": q_next,
            }
        )
        q_cur = q_next
        t += 0.45

    def add_sine(t_start: float, alpha: float, dur: float, freq_hz: float = 1.5, amp: float = 15.0) -> dict:
        nonlocal seq
        filt = 10.0
        rec = []
        k = 0
        while k * 0.02 < dur:
            tt = t_start + k * 0.02
            q_raw = 10.0 + amp * math.sin(2.0 * math.pi * freq_hz * (tt - t_start))
            filt = alpha * filt + (1.0 - alpha) * q_raw
            seq += 1
            commands.append((tt, seq, filt))
            rec.append({"cmd_seq": seq, "t_tx": tt, "q_raw": q_raw, "q_sent": filt})
            k += 1
        return {"freq_hz": freq_hz, "ema_alpha": alpha, "t_start": t_start, "t_end": t_start + dur, "trim_s": 1.0, "commands": rec}

    sine_raw = add_sine(8.5, 0.0, 5.5)
    sine_ema = add_sine(14.5, gt_ema_alpha, 5.5)
    commands.sort(key=lambda x: x[0])

    # Run 100 Hz STM32 tick schedule and record goal_at_servo(t)
    # Each STM32 tick starts at k * 0.010 s; latches latest command arrived by t_tick_start
    cmd_ptr = 0
    accepted_seq = 0
    accepted_tgt = 0.0
    # Store piecewise-constant servo latched goal transitions: (t_effective_s, goal_deg)
    servo_goals: list[tuple[float, float]] = [(0.0, 0.0)]
    mcu_ticks: list[dict] = []
    for tick_k in range(int(total_s / 0.010)):
        t_start = tick_k * 0.010
        while cmd_ptr < len(commands) and (commands[cmd_ptr][0] + gt_bridge_down_ms / 1000.0) <= t_start:
            _, accepted_seq, accepted_tgt = commands[cmd_ptr]
            cmd_ptr += 1
        t_write_end = t_start + SCS_SYNC_WRITE_US / 1e6
        t_effective = t_write_end + gt_servo_dead_ms / 1000.0
        servo_goals.append((t_effective, accepted_tgt))
        t_read = t_start + gt_read_slot_ms / 1000.0
        t_sample = t_start + gt_mcu_work_ms / 1000.0
        t_rx = t_sample + gt_bridge_up_ms / 1000.0
        mcu_ticks.append(
            {
                "seq": tick_k + 1,
                "t_read": t_read,
                "t_rx": t_rx,
                "sample_us": int(round(t_sample * 1e6)),
                "imu_us": int(round((t_sample - 0.002) * 1e6)),
                "work_us": int(round(gt_mcu_work_ms * 1000.0)),
                "period_us": 10000,
                "command_seq": accepted_seq,
                "command_age_us": 0,
                "target": accepted_tgt,
            }
        )

    # Integrate realistic nonlinear BAM HLS1910 DC-motor + Coulomb/load friction @ 2 kHz
    # (1910_m6.json physics: kt=0.6238, R=4.91, arm=0.00178, vin=7.6V -> ~50 ms tracking lag!)
    dt_sim = 0.0005
    n_sim = int(total_s / dt_sim)
    kt, R_ohm, J_eff, vin = 0.6238, 4.91, 0.0023, 7.6
    q = 0.0
    qd = 0.0
    g_ptr = 0
    q_hist = [0.0] * (n_sim + 1)
    qd_hist = [0.0] * (n_sim + 1)
    for i in range(n_sim):
        ts = i * dt_sim
        while g_ptr + 1 < len(servo_goals) and servo_goals[g_ptr + 1][0] <= ts:
            g_ptr += 1
        goal_rad = math.radians(servo_goals[g_ptr][1])
        v_cmd = max(-vin, min(vin, 38.0 * (goal_rad - q)))
        tau_m = (v_cmd - kt * qd) * kt / R_ohm
        fric = 0.035 + 0.0685 * abs(tau_m)
        if abs(qd) < 1e-4:
            tau_net = 0.0 if abs(tau_m) <= fric else tau_m - math.copysign(fric, tau_m)
        else:
            tau_net = tau_m - math.copysign(fric, qd) - 0.00031 * qd
        qd += (tau_net / J_eff) * dt_sim
        q += qd * dt_sim
        q_hist[i + 1] = math.degrees(q)
        qd_hist[i + 1] = math.degrees(qd)

    # Sample synthetic encoder (with 12-bit 0.088 deg quantization!) at exact `t_read`
    frames = []
    for tk in mcu_ticks:
        idx_f = tk["t_read"] / dt_sim
        i0 = max(0, min(n_sim - 1, int(idx_f)))
        frac = idx_f - i0
        ang = q_hist[i0] * (1.0 - frac) + q_hist[i0 + 1] * frac
        vel = qd_hist[i0] * (1.0 - frac) + qd_hist[i0 + 1] * frac
        # Quantize to 12-bit Feetech encoder resolution (360 / 4095 deg)
        ang_q = round(ang / (360.0 / 4095.0)) * (360.0 / 4095.0)
        frames.append(
            {
                "t_rx": tk["t_rx"],
                "seq": tk["seq"],
                "sample_us": tk["sample_us"],
                "imu_us": tk["imu_us"],
                "command_seq": tk["command_seq"],
                "command_age_us": tk["command_age_us"],
                "period_us": tk["period_us"],
                "work_us": tk["work_us"],
                "enabled": True,
                "imu_ok": True,
                "mask": 0x7FFF,
                "angle": ang_q,
                "velocity": vel,
                "target": tk["target"],
            }
        )

    rep = analyze_bridge_experiment(
        joint_id=joint_id,
        frames=frames,
        step_events=step_events,
        sine_raw=sine_raw,
        sine_ema=sine_ema,
        infer_ms_assumed=gt_infer_ms,
        diag_servo_wait_us=gt_servo_wait_ms * 1000.0,
    )
    rep["mode"] = "self-test"
    print_active_report(rep, title="XGO Duck Latency Profiler SELF-TEST (Synthetic Ground-Truth Check)")

    # Strict accuracy assertions
    est_rtt = rep["step_latency_ms"]["T_comm_rtt_ms"]["mean"]
    est_sd = rep["step_latency_ms"]["T_servo_dead_dc_onset_ms"]["mean"]
    est_loop = rep["closed_loop_budget"]["T_loop_dead_mean_ms"]
    est_ema_d = rep["sine_tracking"]["ema_added_lag_measured_ms"]
    gt_ema_d = theoretical_ema_phase_lag_ms(gt_ema_alpha, 1.5, 50.0)

    checks = [
        ("T_comm_rtt_mean", est_rtt, gt_comm_rtt_mean_ms, 1.5),
        ("T_servo_dead_dc_onset", est_sd, gt_servo_dead_ms, 0.8),
        ("T_loop_dead_mean", est_loop, gt_loop_dead_mean_ms, 1.8),
        ("EMA_added_lag_1p5Hz", est_ema_d, gt_ema_d, 0.5),
    ]
    print("SELF-TEST VERIFICATION AGAINST KNOWN GROUND TRUTH:")
    all_ok = True
    for name, got, expected, tol in checks:
        err = abs(got - expected)
        ok = err <= tol
        all_ok &= ok
        status = "PASS" if ok else "FAIL"
        print(f"  [{status}] {name:24s}: measured={got:6.2f} ms | truth={expected:6.2f} ms | err={err:4.2f} ms (tol <= {tol:.1f} ms)")
    if not all_ok:
        raise AssertionError("Self-test failed accuracy bounds!")
    print("  ALL SELF-TEST CHECKS PASSED! (Pure dead-time separated cleanly from ~55 ms motor dynamics.)\n")
    rep["self_test_passed"] = True
    return rep


# ---------------------------------------------------------------------------
# CLI Entry Point
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Unambiguous XGO Duck latency profiler (passive HTTP, direct 100 Hz Bridge active test, offline log analysis, self-test).",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument(
        "--mode",
        required=True,
        choices=("passive", "bridge-step", "offline-log", "self-test"),
        help="Measurement mode.",
    )
    # Passive options
    p.add_argument("--url", default="http://127.0.0.1:9527", help="[passive] Robot HTTP base URL.")
    p.add_argument("--seconds", type=float, default=15.0, help="[passive] Polling duration in seconds.")
    p.add_argument("--poll-hz", type=float, default=10.0, help="[passive] HTTP poll rate (Hz).")
    # Bridge-step options
    p.add_argument("--socket", default="", help="[bridge-step] Router bridge socket path (default APP_SOCKET / DEFAULT_ADDRESS).")
    p.add_argument("--joint", type=int, default=32, help="[bridge-step] Motor ID to actuate (default 32 = head_yaw, safest).")
    p.add_argument("--step-deg", type=float, default=20.0, help="[bridge-step] Step amplitude in degrees (default 20).")
    p.add_argument("--repeats", type=int, default=16, help="[bridge-step] Number of alternating steps (default 16).")
    p.add_argument("--step-hold-s", type=float, default=0.45, help="[bridge-step] Hold time per step in seconds (default 0.45).")
    p.add_argument("--sine-hz", type=float, default=1.5, help="[bridge-step] Sine sweep frequency in Hz (default 1.5).")
    p.add_argument("--sine-amp", type=float, default=15.0, help="[bridge-step] Sine amplitude in degrees (default 15).")
    p.add_argument("--sine-seconds", type=float, default=5.0, help="[bridge-step] Duration of each sine sweep in seconds (default 5.0).")
    p.add_argument("--ema-alpha", type=float, default=None, help="[bridge-step] EMA alpha for Phase 3 (default 0.35 legs / 0.45 head).")
    p.add_argument("--infer-ms", type=float, default=3.5, help="[bridge-step] Runtime ONNX infer_ms to include in T_loop_dead (default 3.5; measure via --mode passive).")
    p.add_argument("--i-suspended-the-robot", action="store_true", help="[bridge-step] Required safety acknowledgement before enabling torque.")
    p.add_argument("--save-raw", action="store_true", help="[bridge-step] Include full 100 Hz raw frame trace in --output JSON.")
    # Offline-log options
    p.add_argument("--log", default="", help="[offline-log] Path to `samples.jsonl` or `servo-feedback.log`.")
    # Common output
    p.add_argument("--output", default="", help="Optional path to save full structured JSON report.")
    return p


def main() -> None:
    parser = build_parser()
    args = parser.parse_args()
    if args.mode == "passive":
        res = run_passive(args)
    elif args.mode == "bridge-step":
        res = run_bridge_step(args)
    elif args.mode == "offline-log":
        if not args.log:
            parser.error("--mode offline-log requires --log <path>")
        res = run_offline_log(args)
    elif args.mode == "self-test":
        res = run_self_test(args)
    else:
        raise ValueError(args.mode)

    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(res, indent=2, ensure_ascii=False), encoding="utf-8")
        print(f"[saved] Structured JSON report written to {out}")


if __name__ == "__main__":
    main()
