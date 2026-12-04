#!/usr/bin/env python
"""Select TMIT Loss BPM sets per area from TMIT survey files.

Usage::

    python select_tmitloss_bpms.py SURVEY.h5 [SURVEY.h5 ...]

Each survey is analyzed for its wire's area. With several surveys, the BPMs
selected in every usable survey of an area form that area's set, which is
then evaluated on each of those surveys.

Selection inputs: the survey's BPM TMIT data, the scanned wire's position
and scan ranges, the SumL of every wire in the area that can be scanned
(slow wires are left out), and the beampaths that run through the area. The configured TMIT Loss set, the scan's TMITLOSS
array and the loss detectors are not used for selection. They are read only
in the comparison section.

Algorithm
---------
1. Pulses.
   - Pulses where most BPMs see no beam (median TMIT below 50% of normal)
     are dropped. A survey missing beam on more than 5% of pulses (e.g. the
     beam went away mid-scan) is rejected.
   - Baseline pulses are the remaining ones with the wire outside every
     scan range.
   - A survey whose wire never reached a scan range is rejected.
   - Each BPM's TMIT is divided by its baseline median.
2. Eligibility. A BPM is dropped if it:
   - has more than 1% NaN pulses,
   - loses the beam on any pulse (e.g. BYKIK'd pulses after TDKIK),
   - is a cavity BPM (name starts with "RFB"),
   - is missing from any beampath through the area.
3. Coherent segments.
   - On baseline pulses, the TMIT ratio of two neighboring BPMs shows only
     resolution noise, unless a loss point with shot-to-shot jitter lies
     between them, such as a collimator scraping a jittering beam.
   - A jitter boundary goes between neighbors whose ratio noise exceeds 3x
     the typical neighbor noise. The exception is when skipping one of the
     two BPMs removes the excess; that BPM is just noisy.
   - BPMs between two boundaries see the same charge, apart from
     resolution noise.
4. Upstream.
   - Candidates are the eligible BPMs before the area's first wire, in the
     same segment as the BPM nearest that wire.
   - BPMs noisier than 1.5x typical are dropped.
   - The 10 nearest the wire are selected.
5. Downstream: eligible BPMs after the area's last wire.
   - Loss = 1 - TMIT / mean of the selected upstream BPMs.
   - Template = median loss of the 5 most downstream BPMs.
   - A survey whose template shows no wire loss above 10x its noise is
     rejected.
   - Capture = slope of a BPM's loss against the template, with the
     baseline-pulse covariance removed so a noisy template does not bias it.
   - Candidates come from the upstream BPMs' segment:
     - If some capture at least 99%, those form the plateau.
     - Otherwise the plateau is the segment's BPMs within 1% of its best
       capture, and the set captures only part of the loss. Crossing the
       jitter boundary would add that boundary's jitter to every pulse.
     - Set ``cross_jitter_boundary=True`` to prefer full capture.
   - BPMs noisier than 1.5x typical are dropped.
   - The 10 most downstream plateau BPMs are selected. This gives margin to
     wires whose scattered beam is lost later than the surveyed wire's.
6. TMIT loss is recomputed with ``TMITLoss._calc_tmit_loss``, the function
   a regular scan uses.
"""

from __future__ import annotations

import argparse
import contextlib
import functools
import io
import math
import warnings
from dataclasses import dataclass

import numpy as np
import slac_db
from slac_measurements.tmit_loss import TMITLoss
from slacwire._constants import VALID_BEAMPATHS, WIRE_AREA_LOOKUP
from slac_measurements.wires.collection.tmit_survey import (
    beampath_bpms,
    load_tmit_survey,
)


@dataclass
class Params:
    max_nan_frac: float = 0.01
    dropout_ratio: float = 0.5
    exclude_prefixes: tuple = ("RFB",)
    boundary_factor: float = 3.0
    noise_factor: float = 1.5
    capture_min: float = 0.99
    tail_size: int = 5
    max_bpms: int = 10
    min_signal_snr: float = 10.0
    max_no_beam_frac: float = 0.05
    cross_jitter_boundary: bool = False


class SurveyRejected(Exception):
    """The survey cannot be used for selection."""


@dataclass
class Selection:
    area: str
    upstream: list[str]
    downstream: list[str]
    rejected: dict[str, str]
    boundaries: list[tuple[str, str]]
    segment: dict[str, int]
    noise: dict[str, float]
    capture: dict[str, float]
    downstream_candidates: list[str]
    full_capture: bool
    baseline: np.ndarray
    beam: np.ndarray
    wires: dict[str, float]
    beampaths: list[str]


def area_wires(area: str, include_slow: bool = False) -> dict[str, float]:
    """SumL of every wire in ``area``.

    Slow wires are left out unless ``include_slow``: they cannot be scanned
    by this software, so the set does not need to serve them. Only
    ``sum_l_meters`` and ``wire_type`` are read.
    """
    wires = slac_db.get_device(area=area)["wires"]
    return {
        name: float(wires[name]["metadata"]["sum_l_meters"])
        for name, wire_area in WIRE_AREA_LOOKUP.items()
        if wire_area == area
        and (include_slow or wires[name]["metadata"].get("wire_type") != "slow")
    }


def area_beampaths(area: str) -> list[str]:
    """Beampaths, among those the wire scan software supports, through ``area``."""
    return [bp for bp in VALID_BEAMPATHS if area in slac_db.get_beampath_areas(bp)]


@functools.lru_cache
def common_bpms(beampaths: tuple[str, ...]) -> frozenset[str]:
    """BPMs present on every beampath in ``beampaths``."""
    with contextlib.redirect_stdout(io.StringIO()):
        sets = [set(beampath_bpms(bp)) for bp in beampaths]
    return frozenset(set.intersection(*sets))


def bpm_matrix(survey) -> tuple[list[str], np.ndarray]:
    """BPM names in beamline order and their TMIT (n_bpms x n_pulses)."""
    meta = survey.collection.metadata
    n_pulses = len(survey.collection.raw_data[meta.wire_name])
    names = [n for n, _ in sorted(survey.bpms.items(), key=lambda kv: kv[1].order)]
    rows = [
        survey.bpms[n].tmit if survey.bpms[n].tmit is not None else np.full(n_pulses, np.nan)
        for n in names
    ]
    return names, np.array(rows, dtype=float)


def select(
    survey, area: str, wires: dict[str, float], beampaths: list[str], p: Params = Params()
) -> Selection:
    meta = survey.collection.metadata
    names, T = bpm_matrix(survey)
    idx = {n: i for i, n in enumerate(names)}
    bpms = survey.bpms

    # 1. Pulses
    pos = np.asarray(survey.collection.raw_data[meta.wire_name], float)
    in_range = np.zeros(len(pos), bool)
    for lo, hi in meta.scan_ranges.values():
        in_range |= (pos >= lo) & (pos <= hi)
    if not in_range.any():
        raise SurveyRejected(
            f"wire never reached a scan range (position {np.nanmin(pos):.0f} to {np.nanmax(pos):.0f})"
        )
    with np.errstate(all="ignore"):
        rough = T / np.nanpercentile(T, 90, axis=1, keepdims=True)
        beam = np.nanmedian(rough, axis=0) >= p.dropout_ratio
        base = beam & ~in_range
        iron = T / np.nanmedian(T[:, base], axis=1, keepdims=True)
    if np.mean(~beam) > p.max_no_beam_frac:
        raise SurveyRejected(f"beam missing on {np.mean(~beam):.0%} of pulses")

    # 2. Eligibility
    on_all = common_bpms(tuple(beampaths))
    rejected: dict[str, str] = {}
    for n in names:
        t = iron[idx[n]][beam]
        if bpms[n].tmit is None:
            rejected[n] = f"no data ({bpms[n].error})"
        elif np.mean(np.isnan(t)) > p.max_nan_frac:
            rejected[n] = f"NaN pulses ({np.mean(np.isnan(t)):.1%})"
        elif np.any(t < p.dropout_ratio):
            rejected[n] = f"beam lost ({int(np.sum(t < p.dropout_ratio))} pulses)"
        elif n.startswith(p.exclude_prefixes):
            rejected[n] = "cavity BPM"
        elif n not in on_all:
            rejected[n] = f"not on all beampaths ({', '.join(beampaths)})"
    elig = [n for n in names if n not in rejected]

    def pair(a, b):
        return float(np.nanstd(iron[idx[a]][base] / iron[idx[b]][base]))

    # 3. Coherent segments
    adj = [pair(a, b) for a, b in zip(elig, elig[1:])]
    thr = p.boundary_factor * float(np.median(adj))
    segment, boundaries = {elig[0]: 0}, []
    for k, v in enumerate(adj):
        if v > thr:
            left_noisy = k >= 1 and pair(elig[k - 1], elig[k + 1]) <= thr
            right_noisy = k + 2 < len(elig) and pair(elig[k], elig[k + 2]) <= thr
            if not (left_noisy or right_noisy):
                boundaries.append((elig[k], elig[k + 1]))
        segment[elig[k + 1]] = len(boundaries)

    def boundary_name(s):
        a, b = boundaries[s]
        return f"{a}|{b}"

    # Wire positions in beamline order: (area rank, z) is comparable even
    # where SumL is discontinuous between areas.
    rank = {a: i for i, a in enumerate(slac_db.get_beampath_areas(meta.beampath))}

    def key(a, z):
        return (rank[a], math.inf if z is None else z)

    first, last = key(area, min(wires.values())), key(area, max(wires.values()))
    up_all = [n for n in elig if key(bpms[n].area, bpms[n].z) < first]
    dn_all = [n for n in elig if key(bpms[n].area, bpms[n].z) > last]
    if not up_all or not dn_all:
        raise SurveyRejected(f"no eligible BPMs {'upstream' if not up_all else 'downstream'} of the area's wires")

    # 4. Upstream
    seg = segment[up_all[-1]]
    up_c = [n for n in up_all if segment[n] == seg][::-1]
    for n in up_all:
        if segment[n] != seg:
            rejected[n] = f"beyond jitter boundary ({boundary_name(seg - 1)})"
    near = up_c[: p.max_bpms + 1]
    noise: dict[str, float] = {}
    for n in up_c:
        ref = [o for o in near if o != n][: p.max_bpms]
        if ref:
            R = np.nanmean(iron[[idx[r] for r in ref]], axis=0)
            noise[n] = float(np.nanstd(iron[idx[n]][base] / R[base]))
        else:
            noise[n] = float("nan")
    typical_up = float(np.nanmedian([noise[n] for n in near])) if len(up_c) > 1 else math.nan
    clean = [n for n in up_c if not noise[n] > p.noise_factor * typical_up]
    for n in up_c:
        if n not in clean:
            rejected[n] = f"noisy ({noise[n]:.3%})"
    upstream = sorted(clean[: p.max_bpms], key=idx.__getitem__)

    # 5. Downstream
    with np.errstate(all="ignore"):
        R = np.nanmean(iron[[idx[n] for n in upstream]], axis=0)
        loss = {n: 1 - iron[idx[n]] / R for n in dn_all}
        noise.update({n: float(np.nanstd(loss[n][base])) for n in dn_all})
        template = np.nanmedian([loss[n] for n in dn_all[-p.tail_size :]], axis=0)
    t_noise = float(np.nanstd(template[base]))
    t_sig = template[beam & in_range]
    t_peak = float(np.mean(np.sort(t_sig[~np.isnan(t_sig)])[-15:]))
    if t_peak < p.min_signal_snr * t_noise:
        raise SurveyRejected(f"no wire loss signal (peak {t_peak:.2%}, noise {t_noise:.3%})")

    def capture_of(y):
        ok = beam & ~np.isnan(y) & ~np.isnan(template)
        okb = ok & base
        c = np.cov(y[ok], template[ok])[0, 1] - np.cov(y[okb], template[okb])[0, 1]
        v = np.var(template[ok], ddof=1) - np.var(template[okb], ddof=1)
        return float(c / v)

    capture = {n: capture_of(loss[n]) for n in dn_all}
    capture.update({n: capture_of(1 - iron[idx[n]] / R) for n in upstream})

    same = [n for n in dn_all if segment[n] == seg]
    full_in_same = any(capture[n] >= p.capture_min for n in same)
    pool = same if same and (full_in_same or not p.cross_jitter_boundary) else dn_all
    for n in dn_all:
        if n not in pool:
            rejected[n] = f"beyond jitter boundary ({boundary_name(seg)})"
    typical_dn = float(np.median([noise[n] for n in pool]))
    quiet = [n for n in pool if noise[n] <= p.noise_factor * typical_dn]
    for n in pool:
        if n not in quiet:
            rejected[n] = f"noisy ({noise[n]:.3%})"
    best = max(capture[n] for n in quiet)
    full_capture = best >= p.capture_min
    target = p.capture_min if full_capture else p.capture_min * best
    start = next(
        (k for k in range(len(quiet)) if all(capture[n] >= target for n in quiet[k:])),
        len(quiet),
    )
    for n in quiet[:start]:
        rejected[n] = f"captures part of the loss ({capture[n]:.1%})"
    downstream = quiet[start:][-p.max_bpms :]

    return Selection(
        area=area,
        upstream=upstream,
        downstream=downstream,
        rejected=rejected,
        boundaries=boundaries,
        segment=segment,
        noise=noise,
        capture=capture,
        downstream_candidates=dn_all,
        full_capture=full_capture,
        baseline=base,
        beam=beam,
        wires=wires,
        beampaths=beampaths,
    )


def tmit_loss(survey, upstream: list[str], downstream: list[str]) -> np.ndarray:
    names, T = bpm_matrix(survey)
    return TMITLoss._calc_tmit_loss(
        T, [names.index(n) for n in upstream], [names.index(n) for n in downstream]
    )


def loss_stats(loss: np.ndarray, sel: Selection) -> str:
    noise = np.nanstd(loss[sel.baseline])
    on = loss[sel.beam]
    on = on[~np.isnan(on)]
    top = np.mean(np.sort(on)[-15:])
    return f"max {on.max():6.2f}%  top-15 mean {top:6.2f}%  noise {noise:.3f}%  SNR {top / noise:4.0f}"


def report(survey, sel: Selection) -> np.ndarray:
    meta = survey.collection.metadata
    print(f"Survey: {meta.wire_name} ({meta.area}) on {meta.beampath}, {meta.timestamp:%Y-%m-%d %H:%M}")
    print(f"Area wires (SumL): {', '.join(f'{w} {z:.1f}' for w, z in sorted(sel.wires.items(), key=lambda kv: kv[1]))}")
    print(f"Set must be valid on: {', '.join(sel.beampaths)}")
    print(f"Pulses: {len(sel.beam)}, no beam {int((~sel.beam).sum())}, baseline {int(sel.baseline.sum())}")
    print("Jitter boundaries: " + (", ".join(f"{a}|{b}" for a, b in sel.boundaries) or "none"))

    reasons: dict[str, list[str]] = {}
    for n, r in sel.rejected.items():
        reasons.setdefault(r.split(" (")[0], []).append(n)
    print("\nRejected:")
    for r, ns in reasons.items():
        shown = ", ".join(ns[:6]) + (f", ... ({len(ns)})" if len(ns) > 6 else "")
        print(f"  {r}: {shown}")

    print("\nUpstream selected (noise vs. neighbors, capture):")
    for n in sel.upstream:
        print(f"  {n:9s} {survey.bpms[n].area:5s} seg {sel.segment[n]}  noise {sel.noise[n]:.3%}  capture {sel.capture[n]:+.3f}")
    print("\nDownstream candidates (segment, capture of template loss, noise):")
    for n in sel.downstream_candidates:
        mark = "SELECTED" if n in sel.downstream else sel.rejected.get(n, "plateau, not selected")
        print(f"  {n:9s} {survey.bpms[n].area:5s} seg {sel.segment[n]}  capture {sel.capture[n]:6.3f}  noise {sel.noise[n]:.3%}  {mark}")

    loss = tmit_loss(survey, sel.upstream, sel.downstream)
    cap = np.mean([sel.capture[n] for n in sel.downstream])
    print(f"\nRecomputed TMIT loss: {loss_stats(loss, sel)}  capture {cap:.1%}"
          + ("" if sel.full_capture else "  (PARTIAL: full capture needs crossing a jitter boundary)"))
    print("\ntmitloss:\n  upstream:\n" + "".join(f"  - {n}\n" for n in sel.upstream)
          + "  downstream:\n" + "".join(f"  - {n}\n" for n in sel.downstream), end="")
    return loss


def compare(survey, sel: Selection, new_loss: np.ndarray) -> None:
    """Compare with the configured set and the default loss detector (not used for selection)."""
    meta = survey.collection.metadata
    raw = survey.collection.raw_data
    print("\n--- Comparison (reads the configured set; not part of selection) ---")
    old = None
    if survey.configured_upstream and survey.configured_downstream:
        old = tmit_loss(survey, survey.configured_upstream, survey.configured_downstream)
        print(f"Configured {len(survey.configured_upstream)}/{len(survey.configured_downstream)}: {loss_stats(old, sel)}")
        print(f"New        {len(sel.upstream)}/{len(sel.downstream)}: {loss_stats(new_loss, sel)}")
    else:
        print("No configured TMIT Loss set for this area.")
    det = meta.default_detector
    if det in raw:
        d = np.asarray(raw[det], float)
        ok = sel.beam
        print(f"correlation with {det}: new {np.corrcoef(d[ok], new_loss[ok])[0, 1]:.4f}"
              + (f", configured {np.corrcoef(d[ok], old[ok])[0, 1]:.4f}" if old is not None else ""))


def consensus(results: list[tuple[str, object, Selection]]) -> None:
    """Per area: BPMs selected in every usable survey, evaluated on each survey."""
    by_area: dict[str, list] = {}
    for item in results:
        by_area.setdefault(item[2].area, []).append(item)
    print(f"\n{'=' * 78}\nArea sets (BPMs selected in every usable survey of the area)")
    for area, items in by_area.items():
        up = [n for n in items[0][2].upstream if all(n in s.upstream for _, _, s in items)]
        dn = [n for n in items[0][2].downstream if all(n in s.downstream for _, _, s in items)]
        wires = sorted({sv.collection.metadata.wire_name for _, sv, _ in items})
        print(f"\n### {area}: {len(items)} surveys ({', '.join(wires)})")
        print(f"upstream   ({len(up)}): {', '.join(up) or '-'}")
        print(f"downstream ({len(dn)}): {', '.join(dn) or '-'}")
        if not up or not dn:
            print("No BPMs common to every survey on one side; review the per-survey reports.")
            continue
        for _, survey, sel in items:
            meta = survey.collection.metadata
            loss = tmit_loss(survey, up, dn)
            cap = np.mean([sel.capture[n] for n in dn])
            line = f"  {meta.wire_name:8s} {meta.timestamp:%H:%M}: {loss_stats(loss, sel)}  capture {cap:.1%}"
            if survey.configured_upstream and survey.configured_downstream:
                old = tmit_loss(survey, survey.configured_upstream, survey.configured_downstream)
                line += f"   | configured noise {np.nanstd(old[sel.baseline]):.3f}%"
            print(line)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("surveys", nargs="+", help="TMITSurvey_*.h5 files")
    parser.add_argument("--no-compare", action="store_true", help="Skip the comparison section")
    args = parser.parse_args()

    warnings.filterwarnings("ignore")
    results = []
    for path in args.surveys:
        if len(args.surveys) > 1:
            print(f"\n{'=' * 78}\n{path}")
        survey = load_tmit_survey(path)
        meta = survey.collection.metadata
        wires = area_wires(meta.area)
        if meta.wire_name not in wires:
            print(f"REJECTED: {meta.wire_name} is not a wire in area {meta.area}.")
            continue
        try:
            sel = select(survey, meta.area, wires, area_beampaths(meta.area))
        except SurveyRejected as e:
            print(f"Survey: {meta.wire_name} ({meta.area}), {meta.timestamp:%Y-%m-%d %H:%M}\nREJECTED: {e}")
            continue
        loss = report(survey, sel)
        if not args.no_compare:
            compare(survey, sel, loss)
        results.append((path, survey, sel))
    if len(args.surveys) > 1 and results:
        consensus(results)


if __name__ == "__main__":
    main()
