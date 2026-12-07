#!/usr/bin/env python3
"""Lowess smoothing of the PRS (Perseus PR1/PR2) reference standards, as DataQC's recalc does it in Matlab.

DataQC (github duttong/dataQC-v_105, recalc_v6.m and the daily recalc_v6_auto.m) smooths each standard's
blank-corrected response, and its sensitivity (response / corrected pressure), within each S segment and
writes both to hats.interp_std_response.  The stored procedure prs_calc_mole_fractions reads them from there.

An S tag (S0-S5, tags 271-276, hats_interpolation = 1 in ccgg.tag_view) on an analysis starts a segment for
that compound; the segment runs to the next S tag of the compound.  Spans: S0 = 1 (no smoothing: the standard's
own value), S1-S5 = 10, 20, 30, 40, 50 points.  An S tag on a sample (a tank, flask, burn ...) starts a segment too: here
(apply_sample_tags) its first standard after the tag opens it.  DataQC fetches standards only and runs the Lowess across
such a break.  The samples between the two standards on either side take the earlier standard's smoothed value before
the tagged sample and the later one's from it (held_curve; prs_calc_mole_fractions).

Matlab's call is mslowess(datenum, y, 'Order', 1, 'Span', span, 'Kernel', 'gaussian'), which is: for each point,
a weighted straight-line fit through the `span` standards nearest to it in time, with weights
exp(-8 (d / h)^2), d = time from the point and h = the largest d among those standards; no robust iterations.
Where the span-th and the next standard are equally far (evenly spaced runs), both are used.  Checked on PR2,
2026-10 to 2026-12: ~98% of standards match the stored values to ~1e-11; the rest sit on such ties, where Matlab's
datenum rounding decides, and differ by at most ~1e-6 (relative).

    prs_lowess.py validate --inst 238 -s 2611 -e 2612 [-p 29]
        recompute a period read only and compare with hats.interp_std_response, segment by segment
"""

import argparse
import os
import sys
from datetime import timedelta

import numpy as np
import pandas as pd

sys.path.insert(0, '/ccg/src/db/db_utils')
sys.path.insert(1, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))     # itxbin (logos_dates)

SPANS = {'S0': 1, 'S1': 10, 'S2': 20, 'S3': 30, 'S4': 40, 'S5': 50}
SPAN_TAG = {v: k for k, v in SPANS.items()}
AUTO_RECALC_TAGS = (312, 313, 315)      # removed by the fetch/recalc procedures before every recalc
INST_START = {58: '2015-06-01', 238: '2026-04-23'}     # PR1, PR2 (pr1_gcwerks2db instrument_history)
NAN_VALUE = -999.99                     # what DataQC writes for a standard it could not smooth


def datenum(t):
    """Matlab datenum (days) of a pandas datetime Series or array."""
    t = pd.to_datetime(pd.Series(t))
    return ((t - pd.Timestamp('1970-01-01')) / pd.Timedelta(days=1)).to_numpy(float) + 719529.0


def mslowess(x, y, span):
    """Matlab mslowess(x, y, 'Order', 1, 'Span', span, 'Kernel', 'gaussian') for x sorted ascending.

    The window is every point no farther from x[i] than its span-th nearest point (itself included), so a tie at the
    edge brings in both.  span <= 1 returns y unchanged."""
    x = np.asarray(x, float)
    y = np.asarray(y, float)
    n = len(x)
    span = int(span)
    if span <= 1 or n == 0:
        return y.copy()
    span = min(span, n)
    out = np.empty(n)
    for i in range(n):
        lo = hi = i         # grow [lo, hi] to the span nearest points
        while hi - lo + 1 < span:
            if lo == 0:
                hi += 1
            elif hi == n - 1:
                lo -= 1
            elif x[i] - x[lo - 1] <= x[hi + 1] - x[i]:
                lo -= 1
            else:
                hi += 1
        h = max(x[i] - x[lo], x[hi] - x[i])
        while lo > 0 and x[i] - x[lo - 1] <= h:         # points as far as the span-th nearest
            lo -= 1
        while hi < n - 1 and x[hi + 1] - x[i] <= h:
            hi += 1
        xs = x[lo:hi + 1] - x[i]
        ys = y[lo:hi + 1]
        w = np.exp(-8.0 * (xs / h) ** 2) if h > 0 else np.ones_like(xs)
        sw, swx, swy = w.sum(), (w * xs).sum(), (w * ys).sum()
        swxx, swxy = (w * xs * xs).sum(), (w * xs * ys).sum()
        det = sw * swxx - swx * swx
        out[i] = (swxx * swy - swx * swxy) / det if det != 0 else swy / sw      # the fitted line at xs = 0
    return out


def smooth_compound(std):
    """Smooth one instrument's standards of one compound, ordered by time.

    std: DataFrame with analysis_num, analysis_datetime, corrected_response, corrected_pressure and
    interpolation_tag ('' or None where the row starts no segment).

    Returns (interp_response, interp_sens, downgrades): two arrays (NaN for standards before the first S tag,
    which DataQC stores as -999.99) and a list of (analysis_num, old_tag, new_tag) for segments shorter than their
    span, which DataQC smooths with the largest span that fits and re-tags."""
    std = std.reset_index(drop=True)
    n = len(std)
    resp = np.full(n, np.nan)
    sens = np.full(n, np.nan)
    downgrades = []
    tags = std['interpolation_tag'].fillna('').astype(str).str.strip()
    starts = [i for i in range(n) if tags[i] in SPANS]
    x = datenum(std['analysis_datetime'])
    y = std['corrected_response'].to_numpy(float)
    ys = y / std['corrected_pressure'].to_numpy(float)
    for k, a in enumerate(starts):
        b = starts[k + 1] if k + 1 < len(starts) else n
        span = SPANS[tags[a]]
        if b - a < span:
            fit = max(s for s in SPAN_TAG if s <= b - a)
            downgrades.append((int(std['analysis_num'][a]), tags[a], SPAN_TAG[fit]))
            span = fit
        resp[a:b] = mslowess(x[a:b], y[a:b], span)
        sens[a:b] = mslowess(x[a:b], ys[a:b], span)
    return resp, sens, downgrades


def smooth_standards(data):
    """smooth_compound() for every compound of a fetch (one instrument).  Adds interp_response and interp_sens
    columns to a copy of data; returns (data, downgrades) with downgrades as (analysis_num, parameter_num, old, new)."""
    data = data.sort_values(['parameter_num', 'analysis_datetime'], kind='stable').reset_index(drop=True)
    data['interp_response'] = np.nan
    data['interp_sens'] = np.nan
    downgrades = []
    for pnum, g in data.groupby('parameter_num', sort=False):
        resp, sens, down = smooth_compound(g)
        data.loc[g.index, 'interp_response'] = resp
        data.loc[g.index, 'interp_sens'] = sens
        downgrades += [(a, int(pnum), old, new) for a, old, new in down]
    return data, downgrades


def fetch_standards(db, inst_num, start, end, pnum=-1, carry_in=False):
    """The standards prs_fetch_blank_corrected_standards returns, read only (the procedure also deletes the
    automatic tags 312/313/315 of the period's standards and resets the blank/standard brackets in raw_data, so
    those tags are ignored here, as they would be after it ran).

    Rows from the compound's last S tag at or before start (looked for up to 6 weeks back) up to, not including, its
    first S tag at or after end; standards with raw_response > 0 and no reject tag.  carry_in=True: carry_in_tags(),
    which the procedure means to do but does not, so DataQC leaves those standards unsmoothed."""
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    adj_start, adj_end = start - timedelta(weeks=6), end + timedelta(weeks=6)
    pfilter = '' if int(pnum) == -1 else f' AND fi.parameter_num = {int(pnum)}'
    tags = pd.DataFrame(db.doquery(
        f"""SELECT a.num AS analysis_num, fi.parameter_num, td.flag, a.analysis_datetime
            FROM hats.analysis a JOIN hats.flags_internal fi ON a.num = fi.analysis_num
            JOIN ccgg.tag_dictionary td ON fi.tag_num = td.num
            WHERE td.hats_interpolation = 1 AND a.analysis_datetime >= %s AND a.analysis_datetime < %s
              AND a.inst_num = %s{pfilter}""", [adj_start, adj_end, int(inst_num)]) or [],
        columns=['analysis_num', 'parameter_num', 'flag', 'analysis_datetime'])
    if not tags.empty:
        tags['analysis_datetime'] = pd.to_datetime(tags['analysis_datetime'])
    lo = tags[tags.analysis_datetime <= start].groupby('parameter_num').analysis_datetime.max().to_dict()
    hi = tags[tags.analysis_datetime >= end].groupby('parameter_num').analysis_datetime.min().to_dict()
    from_t = min([start] + list(lo.values()))
    to_t = max([end] + list(hi.values()))
    vfilter = '' if int(pnum) == -1 else f' AND v.parameter_num = {int(pnum)}'
    data = pd.DataFrame(db.doquery(
        f"""SELECT v.analysis_num, v.parameter_num, v.analysis_datetime, v.sample_type, v.raw_response,
                   v.blank_corrected_response AS corrected_response, v.corrected_pressure
            FROM hats.prs_intermediate_calcs_response_view v
            WHERE v.analysis_datetime >= %s AND v.analysis_datetime < %s AND v.inst_num = %s
              AND v.raw_response > 0 AND v.is_std = 1{vfilter}""", [from_t, to_t, int(inst_num)]) or [],
        columns=['analysis_num', 'parameter_num', 'analysis_datetime', 'sample_type', 'raw_response',
                 'corrected_response', 'corrected_pressure'])
    if data.empty:
        return data.assign(interpolation_tag=pd.Series(dtype=str))
    data['analysis_datetime'] = pd.to_datetime(data['analysis_datetime'])
    first = pd.to_datetime(data.parameter_num.map(lo)).fillna(start)
    last = pd.to_datetime(data.parameter_num.map(hi)).fillna(end)
    data = data[(data.analysis_datetime >= first) & (data.analysis_datetime < last)].copy()
    for c in ('raw_response', 'corrected_response', 'corrected_pressure'):
        data[c] = pd.to_numeric(data[c], errors='coerce')
    flag = tags.drop_duplicates(['analysis_num', 'parameter_num'], keep='last') \
        .set_index(['analysis_num', 'parameter_num'])['flag']
    data['interpolation_tag'] = [flag.get((a, p), '') for a, p in zip(data.analysis_num, data.parameter_num)]
    # rejected standards drop out (automatic 312/313 inside the period are removed by the procedure first)
    anums = sorted({int(a) for a in data.analysis_num})
    rej = set()
    for i in range(0, len(anums), 5000):
        chunk = ','.join(map(str, anums[i:i + 5000]))
        for r in db.doquery(
                f"""SELECT fi.analysis_num, fi.parameter_num, fi.tag_num, a.analysis_datetime
                    FROM hats.flags_internal fi JOIN ccgg.tag_dictionary td ON td.num = fi.tag_num
                    JOIN hats.analysis a ON a.num = fi.analysis_num
                    WHERE td.reject = 1 AND fi.analysis_num IN ({chunk})""") or []:
            if int(r['tag_num']) in AUTO_RECALC_TAGS and start <= pd.Timestamp(r['analysis_datetime']) <= end:
                continue
            rej.add((int(r['analysis_num']), int(r['parameter_num'])))
    data = data[[(int(a), int(p)) not in rej for a, p in zip(data.analysis_num, data.parameter_num)]]
    data = data.sort_values(['parameter_num', 'analysis_datetime'], kind='stable').reset_index(drop=True)
    if carry_in:
        carry_in_tags(db, inst_num, data)
    return data


def carry_in_tags(db, inst_num, data):
    """Give each compound's first standard the S tag of the segment it sits in when it carries none, so it is smoothed:
    the tag is on a sample (the fetch procedure's carry-in tests `is null`, but the column defaults to ''), or more than
    the procedure's 6 weeks back.  data: one instrument's standards; changed in place.  Returns the
    {(analysis_num, parameter_num): flag} given a tag (their segment's length is not known, so they are never downgraded)."""
    carried = {}
    if data.empty:
        return carried
    tags = data['interpolation_tag'].fillna('').astype(str).str.strip()
    for pnum, g in data.groupby('parameter_num'):
        i = g['analysis_datetime'].idxmin()
        if tags[i] in SPANS:
            continue
        r = db.doquery("""SELECT td.flag FROM hats.flags_internal fi JOIN ccgg.tag_dictionary td ON td.num = fi.tag_num
                          JOIN hats.analysis a ON a.num = fi.analysis_num
                          WHERE td.hats_interpolation = 1 AND fi.parameter_num = %s AND a.inst_num = %s
                            AND a.analysis_datetime <= %s ORDER BY a.analysis_datetime DESC LIMIT 1""",
                       [int(pnum), int(inst_num), str(data.at[i, 'analysis_datetime'])]) or []
        if r and r[0]['flag'] in SPANS:
            data.at[i, 'interpolation_tag'] = r[0]['flag']
            carried[(int(data.at[i, 'analysis_num']), int(pnum))] = r[0]['flag']
    return carried


def sample_tags(db, inst_num, start, end, pnum=-1):
    """S tags put on analyses other than standards (tanks, flasks, burns ...) between start and end: DataFrame
    analysis_num, parameter_num, analysis_datetime, flag."""
    pfilter = '' if int(pnum) == -1 else f' AND fi.parameter_num = {int(pnum)}'
    out = pd.DataFrame(db.doquery(
        f"""SELECT a.num AS analysis_num, fi.parameter_num, a.analysis_datetime, td.flag
            FROM hats.flags_internal fi JOIN hats.analysis a ON a.num = fi.analysis_num
            JOIN ccgg.tag_dictionary td ON td.num = fi.tag_num
            WHERE td.hats_interpolation = 1 AND a.sample_type <> 'std' AND a.inst_num = %s
              AND a.analysis_datetime BETWEEN %s AND %s{pfilter}""",
        [int(inst_num), str(pd.Timestamp(start)), str(pd.Timestamp(end))]) or [],
        columns=['analysis_num', 'parameter_num', 'analysis_datetime', 'flag'])
    if not out.empty:
        out['analysis_datetime'] = pd.to_datetime(out['analysis_datetime'])
        out['parameter_num'] = out['parameter_num'].astype(int)
        out['analysis_num'] = out['analysis_num'].astype(int)
    return out.sort_values('analysis_datetime', kind='stable')


def apply_sample_tags(db, inst_num, data):
    """Start a segment at each S tag on a sample that falls among a compound's standards: the first standard after it
    gets its tag for the smoothing, so the Lowess does not run across the break.  DataQC never does this (its fetch
    returns standards only, with their own tags), so a segment started on a sample is smoothed into the one before.
    A standard's own S tag is kept; of several sample tags before one standard the last wins.  A tag before a compound's
    first standard is carry_in_tags()'s, one after its last starts nothing yet.  data: one instrument's standards with
    interpolation_tag; changed in place.  Returns {(std analysis_num, parameter_num): (sample analysis_num, its time)}."""
    moved = {}
    if data.empty:
        return moved
    tags = sample_tags(db, inst_num, data['analysis_datetime'].min(), data['analysis_datetime'].max())
    if tags.empty:
        return moved
    for pnum, g in data.groupby('parameter_num'):
        st = tags[tags.parameter_num == int(pnum)]
        if st.empty:
            continue
        times = g['analysis_datetime'].to_numpy()
        own = g['interpolation_tag'].fillna('').astype(str).str.strip()
        for anum, t, flag in zip(st.analysis_num, st.analysis_datetime, st.flag):
            j = int(np.searchsorted(times, np.datetime64(t), side='right'))
            if j == 0 or j >= len(g) or flag not in SPANS:
                continue
            i = g.index[j]
            if own[i] in SPANS:
                continue        # the standard starts a segment of its own
            data.at[i, 'interpolation_tag'] = flag
            moved[(int(data.at[i, 'analysis_num']), int(pnum))] = (int(anum), pd.Timestamp(t))
    return moved


def segment_breaks(data, moved):
    """held_curve()'s breaks for one compound's smoothed standards: the time of each standard's own S tag and of each
    sample tag apply_sample_tags() moved onto a standard (the sample's time, not the standard's)."""
    tags = data['interpolation_tag'].fillna('').astype(str).str.strip()
    out = []
    for a, p, t, tag in zip(data.analysis_num, data.parameter_num, data.analysis_datetime, tags):
        if tag in SPANS:
            out.append(moved[(int(a), int(p))][1] if (int(a), int(p)) in moved else pd.Timestamp(t))
    return np.array(pd.to_datetime(out), dtype='datetime64[ns]')


def held_curve(t, std_t, std_v, breaks):
    """The smoothed standard response at times t (all numpy datetime64 or float), as the mole fractions use it: linear in
    time between the standards on either side, except where a segment starts between them (a break at b, after the earlier
    standard and at or before the later one): before b the earlier standard's value (its segment held up to the break),
    from b the later one's (the new segment held back to it).  A break on the later standard itself (its own S tag) holds
    the earlier value throughout, as prs_intermediate_calcs_response_view does.  NaN outside the standards.
    Returns (values, held) with held True where a break decided the value."""
    t = np.asarray(t).astype('datetime64[s]').astype(float) if np.asarray(t).dtype.kind == 'M' else np.asarray(t, float)
    x = np.asarray(std_t)
    x = x.astype('datetime64[s]').astype(float) if x.dtype.kind == 'M' else x.astype(float)
    v = np.asarray(std_v, float)
    b = np.asarray(breaks)
    b = np.sort(b.astype('datetime64[s]').astype(float) if b.dtype.kind == 'M' else b.astype(float))
    out = np.interp(t, x, v, left=np.nan, right=np.nan) if len(x) else np.full(len(t), np.nan)
    held = np.zeros(len(t), bool)
    if len(x) < 2 or not len(b):
        return out, held
    post = np.searchsorted(x, t, side='left')        # the standard at or after t
    inside = (post > 0) & (post < len(x)) & (x[np.minimum(post, len(x) - 1)] != t)
    pre = np.clip(post - 1, 0, len(x) - 1)
    post = np.clip(post, 0, len(x) - 1)
    k = np.searchsorted(b, x[post], side='right') - 1                    # the last break at or before the later standard
    bk = np.where(k >= 0, b[np.clip(k, 0, len(b) - 1)], -np.inf)
    held = inside & (bk > x[pre])
    out = np.where(held, np.where(t < bk, v[pre], v[post]), out)
    return out, held


def stored(db, anums_pnums):
    """hats.interp_std_response rows for [(analysis_num, parameter_num)], as a DataFrame."""
    anums = sorted({a for a, _ in anums_pnums})
    rows = []
    for i in range(0, len(anums), 5000):
        rows += db.doquery(f"SELECT analysis_num, parameter_num, interp_response AS stored_response, "
                           f"interp_sens AS stored_sens FROM hats.interp_std_response "
                           f"WHERE analysis_num IN ({','.join(map(str, anums[i:i + 5000]))})") or []
    return pd.DataFrame(rows, columns=['analysis_num', 'parameter_num', 'stored_response', 'stored_sens'])


def validate(db, inst_num, start, end, pnum=-1, tol=1e-6, carry_in=False, with_sample_tags=False):
    """Compare a read-only recompute with hats.interp_std_response.  Returns the per-segment summary.  By default as
    DataQC smooths; with_sample_tags: as prs_recalc does (S tags on samples start segments)."""
    data = fetch_standards(db, inst_num, start, end, pnum, carry_in=carry_in)
    if with_sample_tags:
        apply_sample_tags(db, inst_num, data)
    if data.empty:
        print('no standards in that period')
        return pd.DataFrame(), []
    data, downgrades = smooth_standards(data)
    data = data.merge(stored(db, list(zip(data.analysis_num, data.parameter_num))),
                      on=['analysis_num', 'parameter_num'], how='left')
    for c in ('stored_response', 'stored_sens'):
        data[c] = pd.to_numeric(data[c], errors='coerce')
        data.loc[data[c] <= -999, c] = np.nan
    data['rel'] = (data.interp_response / data.stored_response - 1).abs()
    data['seg'] = (data.interpolation_tag.fillna('') != '').groupby(data.parameter_num).cumsum()
    seg = data.groupby(['parameter_num', 'seg']).agg(
        start=('analysis_datetime', 'first'), tag=('interpolation_tag', 'first'), n=('analysis_num', 'size'),
        missing=('stored_response', lambda s: int(s.isna().sum())), max_rel=('rel', 'max')).reset_index()
    seg['ok'] = seg.max_rel.fillna(0) <= tol
    return seg, downgrades


def _db():
    import db_conn
    return db_conn.HATS_ng()


def main():
    import logos_dates
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest='cmd', required=True)
    v = sub.add_parser('validate', help='compare a read-only recompute with hats.interp_std_response')
    v.add_argument('--inst', type=int, default=238, help='58 (PR1) or 238 (PR2), default 238')
    v.add_argument('-p', '--pnum', type=int, default=-1, help='parameter_num (default all)')
    v.add_argument('--tol', type=float, default=1e-6, help='largest relative difference counted as a match')
    v.add_argument('--carry-in', action='store_true', help="give a segment's first standard a carried-in S tag")
    v.add_argument('--sample-tags', action='store_true', help='S tags on samples start segments (as prs_recalc)')
    v.add_argument('-v', '--verbose', action='store_true', help='list every segment, not only mismatches')
    logos_dates.add_range_args(v)
    a = p.parse_args()
    start, end = logos_dates.resolve(a, inst_start=INST_START.get(a.inst))
    seg, downgrades = validate(_db(), a.inst, start, end, a.pnum, a.tol, a.carry_in, a.sample_tags)
    if seg.empty:
        return
    pd.set_option('display.width', 200)
    pd.set_option('display.max_rows', 500)
    show = seg if a.verbose else seg[~seg.ok]
    if not show.empty:
        print(show.to_string(index=False))
    print(f'{int(seg.ok.sum())} of {len(seg)} segments match (max relative difference <= {a.tol:g}); '
          f'{int(seg.n.sum())} standards')
    for d in downgrades:
        print(f'too short for its span: analysis {d[0]} pnum {d[1]} {d[2]} -> {d[3]}')


if __name__ == '__main__':
    main()
