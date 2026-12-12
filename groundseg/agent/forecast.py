"""Adaptive, self-tuning forecasts over the ground-segment store.

``Forecaster.update()`` pulls only the rows added since the last call (id / rowid cursors per
source), turns them into named time series and feeds each new point to a per-series
``SeriesModel``: a small ensemble of online models (naive, drift, EWMA, Holt, AR(p) by
recursive least squares) that all step on *tick deltas*, so irregular sampling is fine.

Self-tuning:
  * every model's h-step-ahead forecasts are kept until the actual arrives (linear
    interpolation between the observations around the target tick) and scored into an
    exponentially decayed absolute / squared error per horizon;
  * ensemble weights per horizon = softmax(-(relative decayed MAE) / temperature), so the
    mix moves to whatever model is working *now*;
  * hyperparameters (EWMA alpha, Holt alpha/beta, RLS forgetting factor) live as a small grid
    of variants per family; every ``REGRID_EVERY`` points the worst variant of a family is
    replaced by a clone of the best one with its knob moved beyond the grid edge (best at an
    edge) or between the best and its better neighbour (best inside);
  * prediction intervals are the decayed empirical 10%/90% quantiles of the ensemble's
    realized residuals at that horizon (sqrt(h) scaled from the nearest horizon, or a
    diffusion estimate while there are too few);
  * a Page-Hinkley (two-sided, standardized one-step residuals) detector flags level shifts;
    on a shift the error memory is partially reset so the weights re-learn quickly.

State (models + error stats + pending forecasts) is persisted as JSON in
``agent_forecast_state`` so learning continues across restarts, and issued forecasts are logged
to ``agent_forecasts`` with ``actual`` backfilled when the target tick is observed, which gives a
realized-accuracy scorecard (``accuracy()``).  Robust to missing data: no rows means no series,
never an exception.  Stdlib only.
"""
from __future__ import annotations

import bisect
import copy
import json
import logging
import math
import threading
import time
from typing import Any, Iterable, Optional

from ..db import Store
from .state import GameState
from .tools import ToolSpec, _schema, _wrap

log = logging.getLogger("groundseg.agent.forecast")

STATE_VERSION = 1
CURSOR_KEY = "__cursors__"
HORIZONS = (10, 50, 200, 1000)          # tracked (scored) horizons, ticks
OUTLOOK_HORIZONS = (50, 200, 1000)
MATCH_END_TICK = 10080

ERR_DECAY = 0.99            # per scored forecast: ~100-event error memory per horizon
WEIGHT_TEMP = 0.25          # softmax temperature on relative MAE (mae / best_mae)
MIN_SCORED = 3.0            # decayed count below which a model's error is not trusted yet
EVIDENCE_W0 = 10.0          # weights shrink toward the next shorter horizon's until ~this many scores
PRIOR_NAIVE = 0.3           # base prior (no evidence anywhere): naive 30%, the rest uniform
ENVELOPE_SIGMAS = 4.0       # model forecasts are clamped to last +- max(range seen, k*sigma*sqrt(h))
SMALL_SAMPLE_INFLATE = 0.5  # interval widening ~ 1 + k/sqrt(effective independent residuals)
CAL_ETA = 0.1              # adaptive-conformal step: log width multiplier += eta * (miss - 0.2)
MIN_BAND_FRAC = 0.25        # half-width floor as a fraction of the diffusion band (step series)
CAL_BOUND = 1.5             # |log width multiplier| cap
RESID_KEEP = 80             # ensemble residuals kept per horizon for the intervals
RESID_DECAY = 0.98          # per-age weight of a residual in the quantile estimate
MIN_RESID = 8
Z80 = 1.2815515655446004    # N(0,1) 90% quantile -> p10..p90 is an 80% interval

PH_DELTA = 0.5              # Page-Hinkley tolerance, in units of mean |residual|
PH_LAMBDA = 15.0            # Page-Hinkley alarm threshold
PH_CLIP = 6.0               # one wild point cannot raise an alarm on its own
PH_WARMUP = 10
PH_MEAN_ALPHA = 0.01
SCALE_ALPHA = 0.05
SHIFT_KEEP = 0.25           # fraction of error memory kept after a detected shift
MAX_SHIFTS_KEPT = 10

REGRID_EVERY = 150          # observations between hyperparameter re-grids
REGRID_GAP = 1.15           # worst variant must be >= 15% worse than the family's best
REGRID_STEP = 1.8           # knob multiplier when extending the grid past an edge
REGRID_MIN_W = 20.0         # decayed scored count every variant needs at a horizon for it to count

AR_MAX_STEPS = 1000
P_TRACE_MAX = 1e4
DT_ALPHA = 0.1
STEPVAR_ALPHA = 0.02
MAX_RETURNED_SHIFTS = 50

SCHEMA = """
CREATE TABLE IF NOT EXISTS agent_forecast_state (
    series TEXT PRIMARY KEY,
    last_tick INTEGER,
    state TEXT NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS agent_forecasts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    series TEXT NOT NULL,
    made_tick INTEGER NOT NULL,
    horizon INTEGER NOT NULL,
    target_tick INTEGER NOT NULL,
    last REAL,
    p10 REAL,
    p50 REAL,
    p90 REAL,
    actual REAL,
    created_at REAL NOT NULL,
    resolved_at REAL
);
CREATE UNIQUE INDEX IF NOT EXISTS agent_forecasts_key ON agent_forecasts(series, made_tick, horizon);
CREATE INDEX IF NOT EXISTS agent_forecasts_open ON agent_forecasts(series, target_tick) WHERE actual IS NULL;
"""

NAMING_HELP = ("series names: macro:<sector>:price, macro:<sector>:saturation, us:cash, us:beamed_revenue, "
               "us:compute_revenue, us:nev, rival:<company_id>:nev, asset:<assembly_id>:health, "
               "asset:<assembly_id>:temp, earth:<commodity>:price")


# ======================================================================= helpers
def _num(x: Any) -> Optional[float]:
    try:
        v = None if x is None or isinstance(x, bool) else float(x)
    except (TypeError, ValueError):
        return None
    return v if v is not None and math.isfinite(v) else None


def _r(x: Optional[float], sig: int = 6) -> Optional[float]:
    if x is None or not math.isfinite(x):
        return None
    return float(f"{x:.{sig}g}")


def _sectors(macro: Any) -> dict:
    if not isinstance(macro, dict):
        return {}
    s = macro.get("sectors") or (macro.get("macro_economy") or {}).get("sectors") or {}
    return s if isinstance(s, dict) else {}


def _interp(t0: Optional[int], y0: Optional[float], t1: int, y1: float, target: int) -> float:
    if t0 is None or y0 is None or target >= t1 or t1 <= t0:
        return y1
    if target <= t0:
        return y0
    return y0 + (y1 - y0) * (target - t0) / (t1 - t0)


def _damp(phi: float, h: float) -> float:
    """Sum_{i=1..h} phi^i (continuous h), = h for an undamped trend."""
    if phi >= 1.0:
        return float(h)
    return phi * (1.0 - phi ** h) / (1.0 - phi)


def _weighted_quantiles(values: list[float], decay: float, qs: Iterable[float]) -> list[float]:
    n = len(values)
    pairs = sorted((v, decay ** (n - 1 - i)) for i, v in enumerate(values))
    total = sum(w for _, w in pairs)
    out = []
    for q in qs:
        target, cum, pick = q * total, 0.0, pairs[-1][0]
        for v, w in pairs:
            cum += w
            if cum >= target:
                pick = v
                break
        out.append(pick)
    return out


# ======================================================================== models
class _Model:
    kind = "?"
    DEFAULTS: dict = {}
    KNOB_BOUNDS: Optional[tuple[float, float]] = None

    def __init__(self, params: Optional[dict] = None, state: Optional[dict] = None):
        self.p = dict(self.DEFAULTS)
        self.p.update(params or {})
        self.s: dict = dict(state) if state else {}

    @property
    def family(self) -> str:
        return self.kind

    def label(self) -> str:
        if not self.p:
            return self.kind
        return f"{self.kind}(" + ",".join(f"{k}={v:.4g}" for k, v in sorted(self.p.items())) + ")"

    def dump(self) -> dict:
        return {"k": self.kind, "p": self.p, "s": self.s}

    def update(self, t: int, y: float, dt: float) -> None:
        raise NotImplementedError

    def predict(self, h: float, dt_mean: Optional[float] = None) -> Optional[float]:
        raise NotImplementedError

    # hyperparameter knob used by the online re-grid (None: not tunable)
    def knob(self) -> Optional[float]:
        return None

    def set_knob(self, v: float) -> None:
        raise NotImplementedError


class NaiveModel(_Model):
    """Last value."""
    kind = "naive"

    def update(self, t, y, dt):
        self.s["y"] = y

    def predict(self, h, dt_mean=None):
        return self.s.get("y")


class DriftModel(_Model):
    """Last value + average slope since the anchor (first point, or the last regime shift)."""
    kind = "drift"

    def update(self, t, y, dt):
        if "t0" not in self.s:
            self.s["t0"], self.s["y0"] = t, y
        self.s["t"], self.s["y"] = t, y

    def slope(self) -> float:
        s = self.s
        if "t" not in s or s["t"] <= s["t0"]:
            return 0.0
        return (s["y"] - s["y0"]) / (s["t"] - s["t0"])

    def predict(self, h, dt_mean=None):
        if "y" not in self.s:
            return None
        return self.s["y"] + self.slope() * h

    def reset_anchor(self) -> None:
        if "t" in self.s:
            self.s["t0"], self.s["y0"] = self.s["t"], self.s["y"]


class EwmaModel(_Model):
    """Exponentially weighted level; alpha is per tick (effective 1-(1-alpha)^dt per observation)."""
    kind = "ewma"
    DEFAULTS = {"alpha": 0.1}
    KNOB_BOUNDS = (0.003, 0.95)

    def update(self, t, y, dt):
        if "l" not in self.s:
            self.s["l"] = y
            return
        a = 1.0 - (1.0 - self.p["alpha"]) ** max(dt, 1e-9)
        self.s["l"] += a * (y - self.s["l"])

    def predict(self, h, dt_mean=None):
        return self.s.get("l")

    def knob(self):
        return self.p["alpha"]

    def set_knob(self, v):
        self.p["alpha"] = float(v)


class HoltModel(_Model):
    """Holt linear trend (level + per-tick trend), optionally damped (phi < 1), stepping on dt."""
    kind = "holt"
    DEFAULTS = {"alpha": 0.2, "beta": 0.03, "phi": 1.0}
    KNOB_BOUNDS = (0.005, 0.9)

    @property
    def family(self) -> str:
        return "holt" if self.p.get("phi", 1.0) >= 1.0 else "holt_damped"

    def label(self) -> str:
        if self.p.get("phi", 1.0) >= 1.0:
            return f"holt(a={self.p['alpha']:.4g},b={self.p['beta']:.4g})"
        return f"holt(a={self.p['alpha']:.4g},b={self.p['beta']:.4g},phi={self.p['phi']:.4g})"

    def update(self, t, y, dt):
        s = self.s
        if "l" not in s:
            s["l"], s["b"] = y, 0.0     # trend starts flat: a 2-point slope on noisy data is wild
            return
        dt = max(dt, 1e-9)
        phi = self.p.get("phi", 1.0)
        l, b = s["l"], s["b"]
        lp = l + b * _damp(phi, dt)
        a = 1.0 - (1.0 - self.p["alpha"]) ** dt
        bb = 1.0 - (1.0 - self.p["beta"]) ** dt
        l_new = lp + a * (y - lp)
        b_decayed = b * (phi ** dt if phi < 1.0 else 1.0)
        s["l"] = l_new
        s["b"] = b_decayed + bb * ((l_new - l) / dt - b_decayed)

    def predict(self, h, dt_mean=None):
        if "l" not in self.s:
            return None
        return self.s["l"] + self.s["b"] * _damp(self.p.get("phi", 1.0), h)

    def knob(self):
        return self.p["alpha"]

    def set_knob(self, v):
        ratio = float(v) / self.p["alpha"] if self.p["alpha"] > 0 else 1.0
        self.p["alpha"] = float(v)
        self.p["beta"] = min(0.5, max(0.0005, self.p["beta"] * ratio))


class ArRlsModel(_Model):
    """AR(p) with intercept on the (normalized) level, fitted by recursive least squares with
    forgetting factor ``lam``.  Multi-step forecasts iterate round(h / mean tick spacing) steps."""
    kind = "ar"
    DEFAULTS = {"p": 1, "lam": 0.99}
    KNOB_BOUNDS = (0.0005, 0.2)     # on 1 - lam

    @property
    def family(self) -> str:
        return f"ar{int(self.p['p'])}"

    def label(self) -> str:
        return f"ar{int(self.p['p'])}(lam={self.p['lam']:.4g})"

    def _init(self, y: float) -> None:
        p = int(self.p["p"])
        k = p + 1
        self.s.update({"ref": y, "scale": abs(y) if abs(y) > 1e-6 else 1.0, "hist": [],
                       "theta": [0.0, 1.0] + [0.0] * (p - 1),        # random-walk prior
                       "P": [[100.0 if i == j else 0.0 for j in range(k)] for i in range(k)], "n": 0})

    def update(self, t, y, dt):
        if "ref" not in self.s:
            self._init(y)
        s = self.s
        p = int(self.p["p"])
        z = (y - s["ref"]) / s["scale"]
        s["y"] = y
        hist = s["hist"]
        if len(hist) >= p:
            x = [1.0] + hist[::-1][:p]
            P, theta, lam = s["P"], s["theta"], self.p["lam"]
            k = len(x)
            Px = [sum(P[i][j] * x[j] for j in range(k)) for i in range(k)]
            denom = lam + sum(x[i] * Px[i] for i in range(k))
            if denom > 1e-12 and math.isfinite(denom):
                gain = [v / denom for v in Px]
                err = z - sum(theta[i] * x[i] for i in range(k))
                new_theta = [theta[i] + gain[i] * err for i in range(k)]
                newP = [[(P[i][j] - gain[i] * Px[j]) / lam for j in range(k)] for i in range(k)]
                for i in range(k):           # keep it symmetric
                    for j in range(i + 1, k):
                        m = 0.5 * (newP[i][j] + newP[j][i])
                        newP[i][j] = newP[j][i] = m
                tr = sum(newP[i][i] for i in range(k))
                if tr > P_TRACE_MAX:          # covariance wind-up without excitation
                    f = P_TRACE_MAX / tr
                    newP = [[v * f for v in row] for row in newP]
                if all(math.isfinite(v) for v in new_theta) and all(math.isfinite(v) for row in newP for v in row):
                    s["theta"], s["P"] = new_theta, newP
                    s["n"] = s.get("n", 0) + 1
        hist.append(z)
        if len(hist) > p:
            del hist[:-p]

    def coefficients(self) -> Optional[dict]:
        """(intercept, phi_1..phi_p) in original units."""
        if "theta" not in self.s:
            return None
        th, ref, sc = self.s["theta"], self.s["ref"], self.s["scale"]
        phis = th[1:]
        return {"intercept": ref * (1.0 - sum(phis)) + sc * th[0], "phi": list(phis)}

    def predict(self, h, dt_mean=None):
        s = self.s
        if "y" not in s:
            return None
        p = int(self.p["p"])
        if s.get("n", 0) < p + 5 or len(s["hist"]) < p:
            return s["y"]
        steps = max(1, min(AR_MAX_STEPS, int(round(h / max(dt_mean or 1.0, 1e-9)))))
        hist = list(s["hist"][-p:])
        th = s["theta"]
        z = hist[-1]
        for _ in range(steps):
            z = th[0] + sum(th[i + 1] * hist[-1 - i] for i in range(p))
            if not math.isfinite(z) or abs(z) > 1e9:
                return s["y"]
            hist.append(z)
            if len(hist) > p:
                del hist[0]
        return s["ref"] + s["scale"] * z

    def knob(self):
        return 1.0 - self.p["lam"]

    def set_knob(self, v):
        self.p["lam"] = 1.0 - float(v)


MODEL_KINDS = {c.kind: c for c in (NaiveModel, DriftModel, EwmaModel, HoltModel, ArRlsModel)}

DEFAULT_MODELS: tuple = (
    ("naive", {}),
    ("drift", {}),
    ("ewma", {"alpha": 0.02}),
    ("ewma", {"alpha": 0.1}),
    ("ewma", {"alpha": 0.4}),
    ("holt", {"alpha": 0.05, "beta": 0.005}),
    ("holt", {"alpha": 0.2, "beta": 0.03}),
    ("holt", {"alpha": 0.5, "beta": 0.1}),
    ("holt", {"alpha": 0.2, "beta": 0.03, "phi": 0.98}),
    ("ar", {"p": 1, "lam": 0.98}),
    ("ar", {"p": 1, "lam": 0.998}),
    ("ar", {"p": 3, "lam": 0.995}),
)
NAIVE_SLOT = 0


def make_model(kind: str, params: Optional[dict] = None, state: Optional[dict] = None) -> _Model:
    return MODEL_KINDS[kind](params, state)


class PageHinkley:
    """Two-sided Page-Hinkley test on standardized residuals (x - running mean - delta, cumulated)."""

    def __init__(self, delta: float = PH_DELTA, lam: float = PH_LAMBDA, state: Optional[dict] = None):
        self.delta, self.lam = delta, lam
        self.s = dict(state) if state else {"gp": 0.0, "gn": 0.0, "mean": 0.0, "n": 0}

    def step(self, x: float) -> Optional[str]:
        s = self.s
        x = max(-PH_CLIP, min(PH_CLIP, x))
        dev = x - s["mean"]
        s["gp"] = max(0.0, s["gp"] + dev - self.delta)
        s["gn"] = max(0.0, s["gn"] - dev - self.delta)
        s["mean"] += PH_MEAN_ALPHA * (x - s["mean"])
        s["n"] += 1
        if s["gp"] > self.lam:
            self.reset()
            return "up"
        if s["gn"] > self.lam:
            self.reset()
            return "down"
        return None

    def reset(self) -> None:
        self.s.update({"gp": 0.0, "gn": 0.0, "mean": 0.0})


# ================================================================== series engine
class SeriesModel:
    """Online ensemble for one series.  ``observe(t, y)`` ingests a point (ticks strictly increasing),
    ``forecast(h)`` returns the ensemble forecast with an 80% interval."""

    def __init__(self, name: str = "", lo: Optional[float] = None, hi: Optional[float] = None,
                 monotone: bool = False, horizons: Iterable[int] = HORIZONS):
        self.name = name
        self.lo, self.hi, self.monotone = lo, hi, bool(monotone)
        self.horizons = tuple(sorted(int(h) for h in horizons))
        self.models: list[_Model] = [make_model(k, p) for k, p in DEFAULT_MODELS]
        m = len(self.models)
        self.n = 0
        self.t: Optional[int] = None
        self.y: Optional[float] = None
        self.t_first: Optional[int] = None
        self.ymin: Optional[float] = None
        self.ymax: Optional[float] = None
        self.dt_mean: Optional[float] = None
        self.step_var: Optional[float] = None
        self.err = {h: [[0.0, 0.0, 0.0] for _ in range(m)] for h in self.horizons}   # [S|e|, S e^2, W]
        self.ens_err = {h: [0.0, 0.0, 0.0] for h in self.horizons}
        self.resid: dict[int, list[float]] = {h: [] for h in self.horizons}
        self.online = {h: [0, 0.0, 0.0, 0] for h in self.horizons}     # n, S|e_ens|, S|e_naive|, covered
        self.cal = {h: 0.0 for h in self.horizons}    # log interval-width multiplier (online calibration)
        self.pending: dict[int, list] = {h: [] for h in self.horizons}  # [made, target, preds, p50, p10, p90]
        self.last_issue: dict[int, Optional[int]] = {h: None for h in self.horizons}
        self.last_logged: dict[int, Optional[int]] = {h: None for h in self.horizons}
        self.ph = PageHinkley()
        self.scale: Optional[float] = None
        self.shifts: list[dict] = []
        self.since_regrid = 0
        self.regrids = 0

    # ----------------------------------------------------------- strides
    @staticmethod
    def issue_stride(h: int) -> int:
        return max(1, h // 10)

    @staticmethod
    def log_stride(h: int) -> int:
        return max(25, h // 2)

    # ------------------------------------------------------------ public
    def observe(self, t: int, y: float) -> tuple[Optional[dict], list[dict]]:
        """Ingest one point.  Returns (regime shift dict or None, forecasts due for logging)."""
        y = _num(y)
        if y is None:
            return None, []
        t = int(t)
        if self.t is not None and t <= self.t:
            return None, []
        shift = None
        if self.t is None:
            self.t_first = t
            self.ymin = self.ymax = y
            for m in self.models:
                m.update(t, y, 0.0)
        else:
            dt = float(t - self.t)
            t0, y0 = self.t, self.y
            # one-step-ahead ensemble residual for the change detector
            w = self.weights(self.horizons[0])
            preds1 = self._predict_all(dt)
            yhat = self._mix(w, preds1)
            r = y - yhat
            # score every matured forecast
            for h in self.horizons:
                pend = self.pending[h]
                while pend and pend[0][1] <= t:
                    entry = pend.pop(0)
                    self._score(h, entry, _interp(t0, y0, t, y, entry[1]))
            direction = self._detect(r, y0)
            self.dt_mean = dt if self.dt_mean is None else self.dt_mean + DT_ALPHA * (dt - self.dt_mean)
            v = (y - y0) ** 2 / dt
            self.step_var = v if self.step_var is None else self.step_var + STEPVAR_ALPHA * (v - self.step_var)
            for m in self.models:
                m.update(t, y, dt)
            self.ymin, self.ymax = min(self.ymin, y), max(self.ymax, y)
            if direction:
                shift = self._on_shift(t, direction, r)
        self.t, self.y = t, y
        self.n += 1
        self.since_regrid += 1
        if self.since_regrid >= REGRID_EVERY:
            self.since_regrid = 0
            self._regrid()
        return shift, self._issue(t)

    def weights(self, h: int) -> list[float]:
        """softmax(-relative decayed MAE / temperature), shrunk toward the next shorter horizon's weights
        (or the naive-leaning base prior) while this horizon has little realized evidence."""
        h = self._ref_h(h)
        i = self.horizons.index(h)
        prior = self.weights(self.horizons[i - 1]) if i > 0 else self._base_prior()
        st = self.err[h]
        evidence = sum(s[2] for s in st) / len(st)
        maes = [s[0] / s[2] if s[2] >= MIN_SCORED else None for s in st]
        known = sorted(m for m in maes if m is not None)
        if not known or evidence <= 0:
            return prior
        best, med = known[0], known[len(known) // 2]
        floor = 1e-12 + 1e-9 * abs(self.y or 0.0)
        raw = [math.exp(-(((med if m is None else m) + floor) / (best + floor) - 1.0) / WEIGHT_TEMP) for m in maes]
        tot = sum(raw)
        lam = evidence / (evidence + EVIDENCE_W0)
        return [lam * x / tot + (1.0 - lam) * p for x, p in zip(raw, prior)]

    def _base_prior(self) -> list[float]:
        n = len(self.models)
        if n < 2:
            return [1.0] * n
        rest = (1.0 - PRIOR_NAIVE) / (n - 1)
        return [PRIOR_NAIVE if i == NAIVE_SLOT else rest for i in range(n)]

    def forecast(self, h: int) -> Optional[dict]:
        if self.n == 0 or self.y is None:
            return None
        h = max(1, int(h))
        href = self._ref_h(h)
        w = self.weights(href)
        preds = self._predict_all(h)
        p50 = self._mix(w, preds)
        p10, p50, p90 = self._bounded(*self._interval(h, p50))
        weights: dict[str, float] = {}
        for m, wi in zip(self.models, w):
            weights[m.label()] = weights.get(m.label(), 0.0) + wi
        best = max(weights, key=weights.get)
        return {"series": self.name, "horizon": h, "target_tick": self.t + h, "p10": p10, "p50": p50, "p90": p90,
                "last": self.y, "last_tick": self.t, "trend_per_tick": (p50 - self.y) / h, "best_model": best,
                "weights": {k: round(v, 3) for k, v in sorted(weights.items(), key=lambda kv: -kv[1]) if v >= 0.01},
                "skill": self.skill(href), "horizon_ref": href, "n_obs": self.n,
                "regime_shift_tick": self.shifts[-1]["tick"] if self.shifts else None}

    def skill(self, h: int) -> Optional[float]:
        h = self._ref_h(h)
        ens, nv = self.ens_err[h], self.err[h][NAIVE_SLOT]
        if ens[2] < MIN_SCORED or nv[2] < MIN_SCORED:
            return None
        mae_e, mae_n = ens[0] / ens[2], nv[0] / nv[2]
        tol = 1e-9 * max(1.0, abs(self.y or 0.0))
        if mae_n <= tol:
            return 0.0 if mae_e <= tol else None
        return 1.0 - mae_e / mae_n

    def model_mae(self, h: int) -> dict[str, Optional[float]]:
        h = self._ref_h(h)
        return {m.label(): (s[0] / s[2] if s[2] > 0 else None) for m, s in zip(self.models, self.err[h])}

    @property
    def flat(self) -> bool:
        if self.ymin is None:
            return True
        return self.ymax - self.ymin <= 1e-9 * max(1.0, abs(self.ymax))

    # ---------------------------------------------------------- internals
    def _ref_h(self, h: int) -> int:
        if h in self.err:
            return h
        h = max(1, h)
        return min(self.horizons, key=lambda x: abs(math.log(x / h)))

    def _predict_all(self, h: float) -> list[float]:
        y = self.y
        span = (self.ymax - self.ymin) if self.ymin is not None else 0.0
        reach = max(span, ENVELOPE_SIGMAS * math.sqrt(max(self.step_var or 0.0, 0.0) * max(h, 0.0)))
        out = []
        for m in self.models:
            try:
                v = m.predict(h, self.dt_mean)
            except (ArithmeticError, ValueError, TypeError):
                v = None
            if v is None or not math.isfinite(v):
                v = y
            elif y is not None:      # no model may run away (explosive AR, a trend fitted to one jump)
                v = min(y + reach, max(y - reach, v))
            out.append(v)
        return out

    def _quantiles(self, h: int) -> Optional[tuple[float, float]]:
        r = self.resid[h]
        if len(r) < MIN_RESID:
            return None
        q10, q90 = _weighted_quantiles(r, RESID_DECAY, (0.1, 0.9))
        return q10, q90

    def _mix(self, w: list[float], preds: list[float]) -> float:
        """Weighted mean written as last + sum(w * (p - last)): exactly ``last`` when every model agrees."""
        y = self.y if self.y is not None else 0.0
        return y + sum(wi * (pi - y) for wi, pi in zip(w, preds))

    def _interval(self, h: int, p50: float) -> tuple[float, float, float]:
        q10, q90 = self._halfwidths(h)
        for hs in self.horizons:      # a longer horizon is never more certain than a shorter tracked one
            if hs < h:
                s10, s90 = self._halfwidths(hs)
                q10, q90 = min(q10, s10), max(q90, s90)
        return p50 + q10, p50, p50 + q90

    def _halfwidths(self, h: int) -> tuple[float, float]:
        """(q10 <= 0, q90 >= 0) residual offsets: decayed empirical residual quantiles of the nearest tracked
        horizon (sqrt(h) scaled), inflated for small effective samples (overlapping h-step windows carry
        ~spacing/h of a sample each) and by the online coverage calibration; a diffusion band sigma*sqrt(h)
        until there are enough residuals."""
        diff = Z80 * math.sqrt(max(self.step_var or 0.0, 0.0) * h)
        for hr in sorted(self.horizons, key=lambda x: (abs(math.log(x / h)), x)):
            q = self._quantiles(hr)
            if q:
                spacing = max(self.issue_stride(hr), self.dt_mean or 1.0)
                n_eff = max(1.0, len(self.resid[hr]) * min(1.0, spacing / hr))
                cal = math.exp(self.cal[hr])
                f = math.sqrt(h / hr) * (1.0 + SMALL_SAMPLE_INFLATE / math.sqrt(n_eff)) * cal
                floor = MIN_BAND_FRAC * diff * cal
                return min(q[0] * f, -floor, 0.0), max(q[1] * f, floor, 0.0)
        d = diff * math.exp(self.cal[self._ref_h(h)])
        return -d, d

    def _bounded(self, p10: float, p50: float, p90: float) -> tuple[float, float, float]:
        lo = self.lo
        if self.monotone and self.y is not None:
            lo = self.y if lo is None else max(lo, self.y)
        out = []
        for v in (p10, p50, p90):
            if lo is not None:
                v = max(lo, v)
            if self.hi is not None:
                v = min(self.hi, v)
            out.append(v)
        return out[0], out[1], out[2]

    def _score(self, h: int, entry: list, actual: float) -> None:
        _made, _target, preds, p50, p10, p90 = entry
        st = self.err[h]
        for i, p in enumerate(preds):
            if p is None or i >= len(st):
                continue
            e = actual - p
            s = st[i]
            s[0] = ERR_DECAY * s[0] + abs(e)
            s[1] = ERR_DECAY * s[1] + e * e
            s[2] = ERR_DECAY * s[2] + 1.0
        e = actual - p50
        ens = self.ens_err[h]
        ens[0] = ERR_DECAY * ens[0] + abs(e)
        ens[1] = ERR_DECAY * ens[1] + e * e
        ens[2] = ERR_DECAY * ens[2] + 1.0
        res = self.resid[h]
        res.append(e)
        if len(res) > RESID_KEEP:
            del res[:-RESID_KEEP]
        on = self.online[h]
        on[0] += 1
        on[1] += abs(e)
        naive = preds[NAIVE_SLOT] if preds and preds[NAIVE_SLOT] is not None else p50
        on[2] += abs(actual - naive)
        hit = p10 <= actual <= p90
        on[3] += 1 if hit else 0
        # adaptive conformal calibration: widen after misses, narrow after hits, equilibrium at 80% coverage
        self.cal[h] = max(-CAL_BOUND, min(CAL_BOUND, self.cal[h] + CAL_ETA * ((0.0 if hit else 1.0) - 0.2)))

    def _detect(self, r: float, y_prev: float) -> Optional[str]:
        direction = None
        floor = 1e-6 * max(abs(y_prev), 1.0)
        if self.scale is not None and self.n >= PH_WARMUP:
            direction = self.ph.step(r / max(self.scale, floor))
        self.scale = abs(r) if self.scale is None else self.scale + SCALE_ALPHA * (abs(r) - self.scale)
        return direction

    def _on_shift(self, t: int, direction: str, r: float) -> dict:
        for h in self.horizons:
            for s in self.err[h]:
                s[0] *= SHIFT_KEEP
                s[1] *= SHIFT_KEEP
                s[2] *= SHIFT_KEEP
            for i in range(3):
                self.ens_err[h][i] *= SHIFT_KEEP
            res = self.resid[h]
            keep = max(MIN_RESID, len(res) // 4)
            if len(res) > keep:
                del res[:-keep]
        for m in self.models:
            if isinstance(m, DriftModel):
                m.reset_anchor()
        shift = {"series": self.name, "tick": t, "direction": direction, "residual": _r(r),
                 "scale": _r(self.scale), "value": _r(self.y if self.y is not None else None)}
        self.shifts.append(shift)
        del self.shifts[:-MAX_SHIFTS_KEPT]
        return shift

    def _issue(self, t: int) -> list[dict]:
        to_log = []
        for h in self.horizons:
            li = self.last_issue[h]
            if li is not None and t - li < self.issue_stride(h):
                continue
            self.last_issue[h] = t
            w = self.weights(h)
            preds = self._predict_all(h)
            p50 = self._mix(w, preds)
            p10, p50, p90 = self._bounded(*self._interval(h, p50))
            self.pending[h].append([t, t + h, preds, p50, p10, p90])
            ll = self.last_logged[h]
            if ll is None or t - ll >= self.log_stride(h):
                self.last_logged[h] = t
                to_log.append({"series": self.name, "made_tick": t, "horizon": h, "target_tick": t + h,
                               "last": self.y, "p10": p10, "p50": p50, "p90": p90})
        return to_log

    def _family_scores(self, idx: list[int]) -> Optional[dict[int, float]]:
        ratios: dict[int, list[float]] = {i: [] for i in idx}
        for h in self.horizons:
            st = self.err[h]
            if any(st[i][2] < REGRID_MIN_W for i in idx):
                continue
            maes = {i: st[i][0] / st[i][2] for i in idx}
            best = min(maes.values())
            floor = 1e-12 + 1e-9 * abs(self.y or 0.0)
            for i in idx:
                ratios[i].append((maes[i] + floor) / (best + floor))
        if not ratios[idx[0]]:
            return None
        return {i: sum(v) / len(v) for i, v in ratios.items()}

    def _regrid(self) -> None:
        fams: dict[str, list[int]] = {}
        for i, m in enumerate(self.models):
            if m.knob() is not None and m.KNOB_BOUNDS is not None:
                fams.setdefault(m.family, []).append(i)
        for fam, idx in fams.items():
            if len(idx) < 2:
                continue
            scores = self._family_scores(idx)
            if not scores:
                continue
            best = min(idx, key=lambda i: scores[i])
            worst = max(idx, key=lambda i: scores[i])
            if worst == best or scores[worst] < REGRID_GAP:
                continue
            knobs = sorted((self.models[i].knob(), i) for i in idx)
            kb = self.models[best].knob()
            lo_b, hi_b = self.models[best].KNOB_BOUNDS
            pos = [i for _, i in knobs].index(best)
            if pos == len(knobs) - 1:
                new = kb * REGRID_STEP
            elif pos == 0:
                new = kb / REGRID_STEP
            else:
                left, right = knobs[pos - 1], knobs[pos + 1]
                nb = left if scores[left[1]] <= scores[right[1]] else right
                if nb[1] == worst:   # the worse side is being replaced: refine toward the other neighbour
                    nb = right if nb is left else left
                new = math.sqrt(kb * nb[0])
            new = min(hi_b, max(lo_b, new))
            if any(abs(math.log(new / k)) < 0.05 for k, i in knobs if i != worst and k > 0):
                continue
            clone = make_model(self.models[best].kind, copy.deepcopy(self.models[best].p),
                               copy.deepcopy(self.models[best].s))
            clone.set_knob(new)
            self.models[worst] = clone
            for h in self.horizons:
                src = self.err[h][best]
                self.err[h][worst] = [src[0] * 0.5, src[1] * 0.5, src[2] * 0.5]
                for entry in self.pending[h]:
                    entry[2][worst] = None
            self.regrids += 1

    # ------------------------------------------------------- persistence
    def to_dict(self) -> dict:
        hs = lambda d: {str(h): v for h, v in d.items()}  # noqa: E731
        return {"v": STATE_VERSION, "name": self.name, "lo": self.lo, "hi": self.hi, "monotone": self.monotone,
                "horizons": list(self.horizons), "models": [m.dump() for m in self.models], "n": self.n,
                "t": self.t, "y": self.y, "t_first": self.t_first, "ymin": self.ymin, "ymax": self.ymax,
                "dt_mean": self.dt_mean, "step_var": self.step_var, "err": hs(self.err), "ens_err": hs(self.ens_err),
                "resid": hs(self.resid), "online": hs(self.online), "cal": hs(self.cal), "pending": hs(self.pending),
                "last_issue": hs(self.last_issue), "last_logged": hs(self.last_logged), "ph": self.ph.s,
                "scale": self.scale, "shifts": self.shifts, "since_regrid": self.since_regrid,
                "regrids": self.regrids}

    @classmethod
    def from_dict(cls, d: dict) -> "SeriesModel":
        if not isinstance(d, dict) or d.get("v") != STATE_VERSION:
            raise ValueError("incompatible forecast state")
        sm = cls(d.get("name", ""), d.get("lo"), d.get("hi"), d.get("monotone", False), d.get("horizons") or HORIZONS)
        sm.models = [make_model(m["k"], m.get("p"), m.get("s")) for m in d["models"]]
        for k in ("n", "t", "y", "t_first", "ymin", "ymax", "dt_mean", "step_var", "scale", "since_regrid",
                  "regrids"):
            setattr(sm, k, d.get(k, getattr(sm, k)))
        sm.shifts = list(d.get("shifts") or [])
        sm.ph = PageHinkley(state=d.get("ph"))
        for attr in ("err", "ens_err", "resid", "online", "cal", "pending", "last_issue", "last_logged"):
            src = d.get(attr) or {}
            cur = getattr(sm, attr)
            for h in sm.horizons:
                if str(h) in src:
                    cur[h] = src[str(h)]
        m = len(sm.models)
        for h in sm.horizons:
            if len(sm.err[h]) != m:
                raise ValueError("model/error-stat mismatch")
        return sm


def _bounds_for(name: str) -> dict:
    parts = name.split(":")
    last = parts[-1] if parts else ""
    if name.startswith("asset:") and last == "health":
        return {"lo": 0.0, "hi": 1.0}
    if name in ("us:beamed_revenue", "us:compute_revenue"):
        return {"lo": 0.0, "monotone": True}
    if name == "us:cash":
        return {"lo": 0.0}
    if last in ("price", "saturation", "temp"):
        return {"lo": 0.0}
    return {}


# ===================================================================== forecaster
class Forecaster:
    def __init__(self, store: Store, state: GameState | None = None):
        self.store = store
        self.state = state
        self.conn = store.conn
        self.conn.executescript(SCHEMA)
        self._lock = threading.RLock()
        self._series: dict[str, SeriesModel] = {}
        self._cursors: dict[str, int] = {}
        self._open_min: dict[str, int] = {}
        self._loaded = False
        self._now: Optional[int] = None
        self._dirty: set[str] = set()     # series whose state changed but is not persisted yet

    # ================================================================ public
    def update(self, tick: int | None = None) -> dict:
        with self._lock:
            self._load()
            if tick is not None:
                self._now = int(tick)
            pts, cursors = self._collect()
            updated: list[str] = []
            shifts: list[dict] = []
            inserts: list[tuple] = []
            backfills: list[tuple] = []
            now_ts = time.time()
            for name in sorted(pts):
                try:
                    n_new = self._process(name, pts[name], shifts, inserts, backfills, now_ts)
                except Exception as e:   # one broken series must not stop the others
                    log.warning("forecast series %s failed: %s", name, e)
                    continue
                if n_new:
                    updated.append(name)
            self._dirty.update(updated)
            self._write(sorted(self._dirty), cursors, inserts, backfills, now_ts)
            self._dirty.clear()
            self._cursors = cursors
            shifts.sort(key=lambda s: (s.get("tick") or 0, s.get("series") or ""))
            return {"series_updated": len(updated), "points": sum(len(v) for v in pts.values()),
                    "regime_shifts": shifts[-MAX_RETURNED_SHIFTS:], "regime_shift_count": len(shifts)}

    def forecast(self, series: str, horizon: int) -> dict | None:
        with self._lock:
            self._load()
            sm = self._series.get(series)
            if sm is None:
                return None
            fc = sm.forecast(int(horizon))
            if fc is None:
                return None
            self._log_issued([fc])
            return self._round_fc(fc)

    def series_names(self) -> list[str]:
        with self._lock:
            self._load()
            return sorted(n for n, sm in self._series.items() if sm.n > 0)

    def outlook(self, horizons=OUTLOOK_HORIZONS, limit: int = 20) -> list[dict]:
        with self._lock:
            self._load()
            hs = [max(1, int(h)) for h in (horizons or OUTLOOK_HORIZONS)]
            now = self._now_tick()
            ranked = sorted((r, n) for n, sm in self._series.items()
                            for r in [self._relevance(n, sm, now)] if r is not None)
            rows, issued = [], []
            for _, name in ranked[:max(1, int(limit))]:
                sm = self._series[name]
                fcs = [sm.forecast(h) for h in hs]
                fcs = [f for f in fcs if f]
                if not fcs:
                    continue
                issued.extend(fcs)
                row = {"series": name, "last": _r(sm.y), "last_tick": sm.t,
                       "trend_per_tick": _r(fcs[0]["trend_per_tick"], 4), "best_model": fcs[0]["best_model"],
                       "skill": _r(fcs[0]["skill"], 3),
                       "f": {str(f["horizon"]): [_r(f["p10"], 5), _r(f["p50"], 5), _r(f["p90"], 5)] for f in fcs}}
                if sm.shifts and (now is None or sm.shifts[-1]["tick"] >= now - 200):
                    row["regime_shift"] = {k: sm.shifts[-1].get(k) for k in ("tick", "direction")}
                rows.append(row)
            self._log_issued(issued)
            return rows

    def accuracy(self) -> dict:
        with self._lock:
            self._load()
            realized: dict[str, dict] = {}
            rows = self.conn.execute(
                "SELECT series, horizon, COUNT(*) AS n, AVG(ABS(actual - p50)) AS mae, AVG(ABS(actual - last)) AS nmae, "
                "AVG(CASE WHEN actual >= p10 AND actual <= p90 THEN 1.0 ELSE 0.0 END) AS cov FROM agent_forecasts "
                "WHERE actual IS NOT NULL GROUP BY series, horizon ORDER BY series, horizon").fetchall()
            for r in rows:
                realized.setdefault(r["series"], {})[str(r["horizon"])] = {
                    "n": r["n"], "mae": _r(r["mae"]), "naive_mae": _r(r["nmae"]),
                    "skill": _r(self._skill(r["mae"], r["nmae"]), 3), "coverage_p10_p90": _r(r["cov"], 3)}
            online: dict[str, dict] = {}
            for name in sorted(self._series):
                sm = self._series[name]
                per = {}
                for h in sm.horizons:
                    n, se, sn, cov = sm.online[h]
                    if n <= 0:
                        continue
                    per[str(h)] = {"n": n, "mae": _r(se / n), "naive_mae": _r(sn / n),
                                   "skill": _r(self._skill(se / n, sn / n), 3), "coverage_p10_p90": _r(cov / n, 3),
                                   "recent_skill": _r(sm.skill(h), 3)}
                if per:
                    online[name] = per
            summary: dict[str, dict] = {}
            for src_name, src in (("realized", realized), ("online", online)):
                by_h: dict[str, list] = {}
                for per in src.values():
                    for h, v in per.items():
                        by_h.setdefault(h, []).append(v)
                for h, vals in sorted(by_h.items(), key=lambda kv: int(kv[0])):
                    # flat series (naive error 0) say nothing about skill
                    sk = sorted(v["skill"] for v in vals if v["skill"] is not None and v["n"] >= 5
                                and (v["naive_mae"] or 0.0) > 0.0)
                    cv = [v["coverage_p10_p90"] for v in vals if v["coverage_p10_p90"] is not None and v["n"] >= 5]
                    summary.setdefault(src_name, {})[h] = {
                        "series": len(vals), "forecasts": sum(v["n"] for v in vals),
                        "median_skill": _r(sk[len(sk) // 2], 3) if sk else None,
                        "mean_coverage": _r(sum(cv) / len(cv), 3) if cv else None}
            return {"summary": summary, "realized": realized, "online": online,
                    "note": "skill = 1 - MAE(ensemble p50)/MAE(naive last value); coverage target 0.8 (p10..p90)"}

    # =========================================================== plumbing
    @staticmethod
    def _skill(mae: Optional[float], nmae: Optional[float]) -> Optional[float]:
        if mae is None or nmae is None:
            return None
        if nmae <= 1e-12:
            return 0.0 if mae <= 1e-12 else None
        return 1.0 - mae / nmae

    @staticmethod
    def _round_fc(fc: dict) -> dict:
        out = dict(fc)
        for k in ("p10", "p50", "p90", "last"):
            out[k] = _r(out[k])
        out["trend_per_tick"] = _r(out["trend_per_tick"], 5)
        out["skill"] = _r(out["skill"], 3)
        return out

    def _now_tick(self) -> Optional[int]:
        if self._now is not None:
            return self._now
        if self.state is not None:
            try:
                t = self.state.tick()
                if t is not None:
                    return int(t)
            except Exception:
                pass
        ticks = [sm.t for sm in self._series.values() if sm.t is not None]
        return max(ticks) if ticks else None

    def _relevance(self, name: str, sm: SeriesModel, now: Optional[int]) -> Optional[tuple]:
        if sm.n == 0 or sm.t is None:
            return None
        parts = name.split(":")
        fresh = now is None or sm.t >= now - 200
        if parts[0] == "us":
            order = {"cash": 0, "beamed_revenue": 1, "compute_revenue": 2, "nev": 3}
            if parts[-1].endswith("revenue") and sm.flat and (sm.y or 0.0) == 0.0:
                return None
            return (0, order.get(parts[-1], 9), 0.0)
        if parts[0] == "macro":
            return (1 if not sm.flat else 5, 0 if parts[-1] == "price" else 1, 0.0)
        if parts[0] == "asset":
            if not fresh or (parts[-1] == "health" and (sm.y or 0.0) <= 0.05):
                return None
            if parts[-1] == "health":
                return (2, 0, float(sm.y or 0.0))
            return (4, 0, -float(sm.y or 0.0)) if (sm.y or 0.0) > 300.0 else None
        if parts[0] == "earth":
            return None if sm.flat else (6, 0, 0.0)
        if parts[0] == "rival":
            return (3, 0, -float(sm.y or 0.0))
        return (9, 0, 0.0)

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        for r in self.conn.execute("SELECT series, state FROM agent_forecast_state").fetchall():
            try:
                d = json.loads(r["state"])
                if r["series"] == CURSOR_KEY:
                    if isinstance(d, dict):
                        self._cursors = {k: int(v) for k, v in d.items() if isinstance(v, (int, float))}
                    continue
                self._series[r["series"]] = SeriesModel.from_dict(d)
            except Exception as e:   # corrupt / old state: that series starts fresh
                log.warning("dropping forecast state for %s: %s", r["series"], e)
        for r in self.conn.execute("SELECT series, MIN(target_tick) AS t FROM agent_forecasts WHERE actual IS NULL "
                                   "GROUP BY series").fetchall():
            if r["t"] is not None:
                self._open_min[r["series"]] = int(r["t"])

    def _our_company(self) -> Optional[str]:
        try:
            hello = self.store.get_meta("hello") or {}
        except Exception:
            return None
        cid = hello.get("company_id") if isinstance(hello, dict) else None
        return str(cid) if cid else None

    def _collect(self) -> tuple[dict[str, dict[int, float]], dict[str, int]]:
        cur = dict(self._cursors)
        pts: dict[str, dict[int, float]] = {}

        def add(name: str, tick: Any, value: Any) -> None:
            t, v = _num(tick), _num(value)
            if t is None or v is None:
                return
            pts.setdefault(name, {})[int(t)] = v

        def rows(sql: str, key: str, table: Optional[str] = None):
            try:
                if table and cur.get(key, 0) > 0:
                    # rowids of tables without an INTEGER PRIMARY KEY can be renumbered (VACUUM): re-read
                    # everything if the cursor is past the end (points already seen are dropped by tick)
                    mx = self.conn.execute(f"SELECT MAX(rowid) FROM {table}").fetchone()[0]
                    if mx is None or int(mx) < cur[key]:
                        cur[key] = 0
                out = self.conn.execute(sql, (cur.get(key, 0),)).fetchall()
            except Exception as e:
                log.warning("forecast source %s unavailable: %s", key, e)
                return []
            if out:
                cur[key] = int(out[-1][0])
            return out

        def load(r) -> Any:
            try:
                return json.loads(r["data"])
            except (TypeError, ValueError):
                return None

        for r in rows("SELECT id, tick, data FROM market_snapshots WHERE source='macro' AND id > ? ORDER BY id", "macro"):
            d = load(r)
            tick = r["tick"] if r["tick"] is not None else (d or {}).get("tick") if isinstance(d, dict) else None
            for sid, s in _sectors(d).items():
                if isinstance(s, dict):
                    add(f"macro:{sid}:price", tick, s.get("clearing_price_usd"))
                    add(f"macro:{sid}:saturation", tick, s.get("saturation_ratio"))
        us = self._our_company()
        for r in rows("SELECT id, tick, data FROM market_snapshots WHERE source='leaderboard' AND id > ? ORDER BY id",
                      "leaderboard"):
            d = load(r)
            if not isinstance(d, dict):
                continue
            tick = r["tick"] if r["tick"] is not None else d.get("tick")
            lb = d.get("leaderboard")
            for row in lb if isinstance(lb, list) else []:
                sc = row.get("score") if isinstance(row, dict) else None
                if not isinstance(sc, dict) or not sc.get("company_id"):
                    continue
                cid = str(sc["company_id"])
                add("us:nev" if us and cid == us else f"rival:{cid}:nev", tick, sc.get("net_economic_value"))
        for r in rows("SELECT id, tick, data FROM state_snapshots WHERE kind='catalog' AND id > ? ORDER BY id", "catalog"):
            d = load(r)
            if not isinstance(d, dict):
                continue
            tick = r["tick"] if r["tick"] is not None else d.get("tick")
            spot = d.get("spot_prices_earth")
            for com, p in (spot.items() if isinstance(spot, dict) else []):
                add(f"earth:{com}:price", tick, p)
        for r in rows("SELECT rowid, tick, cash, beamed_power_revenue_usd, orbital_compute_revenue_usd "
                      "FROM telemetry_pulses WHERE rowid > ? ORDER BY rowid", "pulses", "telemetry_pulses"):
            add("us:cash", r["tick"], r["cash"])
            add("us:beamed_revenue", r["tick"], r["beamed_power_revenue_usd"])
            add("us:compute_revenue", r["tick"], r["orbital_compute_revenue_usd"])
        for r in rows("SELECT rowid, tick, assembly_id, data FROM assembly_telemetry WHERE rowid > ? ORDER BY rowid",
                      "assets", "assembly_telemetry"):
            d = load(r)
            if not isinstance(d, dict) or not r["assembly_id"]:
                continue
            add(f"asset:{r['assembly_id']}:health", r["tick"], d.get("health"))
            add(f"asset:{r['assembly_id']}:temp", r["tick"], d.get("bus_temp_k"))
        return pts, cur

    def _process(self, name: str, points: dict[int, float], shifts: list, inserts: list, backfills: list,
                 now_ts: float) -> int:
        sm = self._series.get(name)
        if sm is None:
            sm = SeriesModel(name, **_bounds_for(name))
        items = sorted(points.items())
        if sm.t is not None:
            items = [(t, y) for t, y in items if t > sm.t]
        if not items:
            return 0
        # open logged forecasts awaiting an actual: (target, db id or None, insert row or None)
        opens: list[tuple[int, int, Optional[int], Optional[list]]] = []
        seq = 0
        om = self._open_min.get(name)
        if om is not None and items[-1][0] >= om:
            for r in self.conn.execute("SELECT id, target_tick FROM agent_forecasts WHERE series=? AND actual IS NULL "
                                       "ORDER BY target_tick", (name,)).fetchall():
                opens.append((int(r["target_tick"]), seq, int(r["id"]), None))
                seq += 1
        n_new = 0
        for t, y in items:
            t0, y0 = sm.t, sm.y
            shift, to_log = sm.observe(t, y)
            if sm.t != t:     # rejected (non-finite)
                continue
            n_new += 1
            while opens and opens[0][0] <= t:
                target, _, rid, row = opens.pop(0)
                actual = _interp(t0, y0, t, y, target)
                if rid is not None:
                    backfills.append((actual, now_ts, rid))
                elif row is not None:
                    row[8], row[10] = actual, now_ts
            if shift:
                shifts.append(shift)
            for f in to_log:
                row = [name, f["made_tick"], f["horizon"], f["target_tick"], f["last"], f["p10"], f["p50"], f["p90"],
                       None, now_ts, None]
                inserts.append(row)
                bisect.insort(opens, (f["target_tick"], seq, None, row))
                seq += 1
        if n_new:
            self._series[name] = sm
        if om is not None and items[-1][0] < om:
            remaining = [om] + [o[0] for o in opens]
        else:
            remaining = [o[0] for o in opens]
        if remaining:
            self._open_min[name] = min(remaining)
        else:
            self._open_min.pop(name, None)
        return n_new

    def _write(self, updated: list[str], cursors: dict, inserts: list, backfills: list, now_ts: float) -> None:
        if not (updated or inserts or backfills or cursors != self._cursors):
            return
        c = self.conn
        c.execute("BEGIN IMMEDIATE")
        try:
            if inserts:
                c.executemany("INSERT OR IGNORE INTO agent_forecasts(series, made_tick, horizon, target_tick, last, p10, "
                              "p50, p90, actual, created_at, resolved_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                              [tuple(r) for r in inserts])
            if backfills:
                c.executemany("UPDATE agent_forecasts SET actual=?, resolved_at=? WHERE id=? AND actual IS NULL",
                              backfills)
            rows = [(n, self._series[n].t, json.dumps(self._series[n].to_dict(), separators=(",", ":")), now_ts)
                    for n in updated]
            rows.append((CURSOR_KEY, None, json.dumps(cursors, separators=(",", ":")), now_ts))
            c.executemany("INSERT INTO agent_forecast_state(series, last_tick, state, updated_at) VALUES(?,?,?,?) "
                          "ON CONFLICT(series) DO UPDATE SET last_tick=excluded.last_tick, state=excluded.state, "
                          "updated_at=excluded.updated_at", rows)
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise

    def _log_issued(self, fcs: list[dict]) -> None:
        rows = [(f["series"], f["last_tick"], f["horizon"], f["target_tick"], f["last"], f["p10"], f["p50"], f["p90"],
                 time.time()) for f in fcs if f and f.get("last_tick") is not None]
        if not rows:
            return
        try:
            self.conn.executemany("INSERT OR IGNORE INTO agent_forecasts(series, made_tick, horizon, target_tick, last, "
                                  "p10, p50, p90, created_at) VALUES(?,?,?,?,?,?,?,?,?)", rows)
        except Exception as e:   # logging is best-effort
            log.warning("could not log forecasts: %s", e)
            return
        for r in rows:
            cur = self._open_min.get(r[0])
            self._open_min[r[0]] = r[3] if cur is None else min(cur, r[3])


# ======================================================================== tools
def _safe_update(f: Forecaster) -> Optional[str]:
    try:
        f.update()
        return None
    except Exception as e:   # stale forecasts are still useful
        log.warning("forecast update in tool failed: %s", e)
        return f"{type(e).__name__}: {e}"[:300]


def forecast_tools(f: Forecaster) -> list[ToolSpec]:
    def get_forecast(args: dict) -> Any:
        err = _safe_update(f)
        series = args.get("series")
        h = args.get("horizon")
        if h is not None:
            h = max(1, min(MATCH_END_TICK, int(h)))
        if series not in (None, ""):
            series = str(series)
            out = f.forecast(series, h or 50)
            if out is not None:
                return out if not err else {**out, "update_error": err}
            names = f.series_names()
            matches = [n for n in names if series.lower() in n.lower()]
            if matches:
                fcs = [x for x in (f.forecast(n, h or 50) for n in matches[:8]) if x]
                return {"matched": len(matches), "forecasts": fcs, "other_matches": matches[8:40]}
            return {"error": f"unknown series {series!r} (or no data yet)", "known_series": names[:60],
                    "known_count": len(names), "naming": NAMING_HELP}
        hs = (h,) if h else OUTLOOK_HORIZONS
        rows = f.outlook(horizons=hs, limit=20)
        out = {"horizons": list(hs), "outlook": rows, "series_count": len(f.series_names()),
               "legend": "f: {horizon: [p10, p50, p90]} at last_tick + horizon; skill = 1 - MAE/MAE(naive), "
                         ">0 beats last-value", "naming": NAMING_HELP}
        if err:
            out["update_error"] = err
        return out

    def forecast_accuracy(args: dict) -> Any:
        err = _safe_update(f)
        acc = f.accuracy()
        prefix = args.get("series_prefix")
        if prefix:
            acc["realized"] = {k: v for k, v in acc["realized"].items() if k.startswith(str(prefix))}
            acc["online"] = {k: v for k, v in acc["online"].items() if k.startswith(str(prefix))}
        if err:
            acc["update_error"] = err
        return acc

    return [
        ToolSpec(
            name="get_forecast",
            description=("Adaptive forecasts (self-tuning ensemble: naive/drift/EWMA/Holt/AR, weights follow recent "
                         "accuracy) with p10/p50/p90 bands. With 'series' (e.g. macro:orbital_compute:price, us:cash, "
                         "asset:<id>:health, rival:<company_id>:nev; a substring matches several) returns that "
                         "forecast at 'horizon' ticks ahead (default 50) incl. trend_per_tick, best_model, weights, "
                         "skill vs naive, last regime shift. Without 'series' returns an outlook table of the most "
                         "decision-relevant series (horizons 50/200/1000, or just 'horizon')."),
            input_schema=_schema({
                "series": {"type": "string", "description": NAMING_HELP},
                "horizon": {"type": "integer", "minimum": 1, "maximum": MATCH_END_TICK,
                            "description": "Ticks ahead (default 50 for one series; outlook uses 50/200/1000)."}}),
            handler=_wrap(get_forecast)),
        ToolSpec(
            name="forecast_accuracy",
            description=("Scorecard of the forecaster: per series and horizon realized MAE, naive MAE, skill "
                         "(1 - MAE/MAE_naive, >0 beats last value) and p10-p90 coverage (target 0.8), from logged "
                         "forecasts whose target tick has passed, plus online stats and a per-horizon summary."),
            input_schema=_schema({"series_prefix": {"type": "string",
                                                    "description": "Only series starting with this, e.g. 'macro:'."}}),
            handler=_wrap(forecast_accuracy)),
    ]
