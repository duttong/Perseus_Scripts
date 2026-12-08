#!/usr/bin/env python3
"""PRS (Perseus PR1/PR2) recalculation: DataQC's Recalc (recalc_v6.m) in Python.

Steps, per instrument, as recalc_v6 and the daily recalc_v6_auto.m:
  1. CALL hats.prs_fetch_blank_corrected_standards(start, end, pnum, quick, inst): the blank-corrected standards
     with their S tags.  The procedure also deletes the automatic tags 312/313/315 of the period's standards and
     resets the blank/standard brackets in hats.raw_data (quick = 1 only those of tagged blanks/standards).
  2. Lowess-smooth each S segment (prs_lowess.py) and write hats.interp_std_response
     (interp_response, interp_sens; -999.99 where a standard could not be smoothed).  A compound whose first standard
     carries no S tag is given the tag of the segment it sits in (prs_lowess.carry_in_tags; DataQC leaves it
     unsmoothed).  A segment runs past the period's ends and is written whole.
     An S tag on a sample (tank, flask, burn ...) starts a segment at the first standard after it
     (prs_lowess.apply_sample_tags); DataQC runs the Lowess across it.
  3. A segment with fewer standards than its span is smoothed with the largest span that fits, and its S tag is
     changed to match in hats.flags_internal (on the sample, for a segment started on one).
  4. CALL hats.callProcForPeriod('prs_calc_mole_fractions', start, end, pnum, 1, inst): normalized responses,
     non-linearity, mole fractions, preliminary tags, pair/injection-difference and negative-value tags, and
     hats.calibrations, a month at a time.  The period is widened to the samples next to standards outside it whose
     smoothing changed (mf_period), so they do not keep mole fractions from the old smoothing.  A compound with no
     usable standard is left as it was (DataQC's Recalc stops with an error there).

--recalibrate is DataQC's Recalibrate (Calibrations menu, recalib_v3.m) instead: no smoothing, only
  CALL hats.callProcForPeriod('prs_update_std_mole_fractions', start, end, pnum, 1, inst), which writes
  hats.mole_fractions.C_reported = hats.relative_ratio.RL_reported (stored by the last recalc) x the current scale
  assignment of the analysis's standard tank (coef0 + coef1 (t - tzero) + coef2 (t - tzero)^2), every sample type.
  For a changed tank value; seconds a month.  Tags, pair differences and hats.calibrations are left as they are
  (as DataQC).  RL_reported has 4 decimals, so values with an unchanged assignment move by up to 5e-5 x the
  assignment (0.005% at a ratio of 1).  Without -i it reports, per compound, how many values would change.

Without -i nothing is written: the standards are fetched read only (prs_lowess.fetch_standards) and the report
shows what step 2 would change in hats.interp_std_response and which S tags step 3 would change.

    prs_recalc.py                       both instruments, the start of last month to now (the daily window)
    prs_recalc.py --inst 238 -p 29 -s 2611 -e 2612 -i
    prs_recalc.py --inst 58 --year 2019 --quick -i
    prs_recalc.py --recalibrate --inst 238 -p 37 -s 2611 -e 2612 [-i]

While it writes it holds the MySQL lock hats.prs_recalc (GET_LOCK: one PRS recalc at a time across hosts, the
lds web page's Recalc now on omi and the Load page's jobs on catsdata), and, run from the command line, the 'pr1'
file lock (logos_lock.py, shared with prs_ingest.py on this host).  DataQC takes neither.
"""

import argparse
import os
import sys
import time

import numpy as np
import pandas as pd

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(1, os.path.dirname(_HERE))          # itxbin: logos_dates, logos_lock
sys.path.insert(0, '/ccg/src/db/db_utils')

import prs_lowess as lw

INSTS = {58: 'PR1', 238: 'PR2'}
LOCK_NAME = 'hats.prs_recalc'


def _sql_time(t):
    return pd.Timestamp(t).strftime('%Y-%m-%d %H:%M:%S')


def call_result(db, sql, params=None):
    """Run a CALL and return its last result set that has rows, as a DataFrame (the procedures run selects of
    their own along the way).  Autocommit, as db_conn's doquery."""
    conn = db._conn
    conn.autocommit(True)
    cur = conn.cursor()
    try:
        cur.execute(sql, params)
        best = None
        while True:
            if cur.description:
                rows = cur.fetchall()
                if rows:
                    best = pd.DataFrame(list(rows), columns=[c[0] for c in cur.description])
            if not cur.nextset():
                break
        return best
    finally:
        cur.close()


class Busy(RuntimeError):
    """Another PRS recalc holds the lock."""


def db_lock(db, wait):
    """Take the hats.prs_recalc lock, waiting up to wait seconds; False if another recalc holds it."""
    r = call_result(db, 'SELECT GET_LOCK(%s, %s) AS got', [LOCK_NAME, int(wait)])
    return r is not None and r['got'].iloc[0] is not None and int(r['got'].iloc[0]) == 1


def db_unlock(db):
    call_result(db, 'SELECT RELEASE_LOCK(%s) AS released', [LOCK_NAME])


def recalc_period(db, start, end, pnum=-1, insts=None, quick=False, wait=0, log=print):
    """recalc(..., insert=True) for each instrument with data in the period (or insts), under the hats.prs_recalc
    lock.  Raises Busy when another recalc keeps it longer than wait seconds.  Returns {inst_num: standards smoothed}
    (0: no usable standard, nothing recalculated)."""
    if not db_lock(db, wait):
        raise Busy('another PRS recalc is running (a Load page job or Recalc now); try again shortly')
    try:
        done = {}
        for inst in insts or instruments_in(db, start, end):
            data, _ = recalc(db, inst, start, end, pnum, quick, insert=True, log=log)
            done[inst] = len(data)
        return done
    finally:
        db_unlock(db)


def instruments_in(db, start, end):
    rows = db.doquery('SELECT DISTINCT inst_num FROM hats.analysis WHERE analysis_datetime BETWEEN %s AND %s '
                      'AND inst_num IN (58, 238)', [_sql_time(start), _sql_time(end)]) or []
    return sorted(int(r['inst_num']) for r in rows)


def tag_nums(db):
    """S flag -> tag_num (ccgg.tag_view, hats_interpolation = 1)."""
    rows = db.doquery('SELECT flag, tag_num FROM ccgg.tag_view WHERE hats_interpolation = 1') or []
    return {r['flag']: int(r['tag_num']) for r in rows}


def write_interp(db, data, log=print):
    """Upsert hats.interp_std_response from smoothed standards (NaN -> -999.99, as DataQC)."""
    rows = [(int(a), int(p), float(r) if np.isfinite(r) else lw.NAN_VALUE, float(s) if np.isfinite(s) else lw.NAN_VALUE)
            for a, p, r, s in zip(data.analysis_num, data.parameter_num, data.interp_response, data.interp_sens)]
    sql = ('INSERT INTO hats.interp_std_response (analysis_num, parameter_num, interp_response, interp_sens) '
           'VALUES (%s, %s, %s, %s) ON DUPLICATE KEY UPDATE interp_response = VALUES(interp_response), '
           'interp_sens = VALUES(interp_sens)')
    for i in range(0, len(rows), 5000):
        db.doquery(sql, rows[i:i + 5000], multiInsert=True)
    log(f'  interp_std_response: {len(rows)} rows written')


def retag_short_segments(db, downgrades, log=print):
    """Change the S tag of segments shorter than their span (DataQC: UPDATE ... WHERE iflag = old)."""
    if not downgrades:
        return
    nums = tag_nums(db)
    for anum, pnum, old, new in downgrades:
        db.doquery('UPDATE hats.flags_internal SET iflag = %s, tag_num = %s '
                   'WHERE analysis_num = %s AND parameter_num = %s AND tag_num = %s',
                   [new, nums[new], anum, pnum, nums[old]])
        log(f'  analysis {anum} pnum {pnum}: {old} -> {new} (segment shorter than its span)')


def neighbor_std(db, inst_num, t, before, skip=1):
    """The time of the standard analysis next to t (before or after it), skip standards further on (one more than the
    nearest, in case that one is rejected for the compound); None at the end of the record."""
    op, order = ('<', 'DESC') if before else ('>', 'ASC')
    r = db.doquery(f"SELECT analysis_datetime t FROM hats.analysis WHERE inst_num = %s AND sample_type = 'std' "
                   f"AND analysis_datetime {op} %s ORDER BY analysis_datetime {order} LIMIT %s",
                   [int(inst_num), _sql_time(t), skip + 1]) or []
    return pd.Timestamp(r[-1]['t']) if r else None


def mf_period(db, inst_num, start, end, data):
    """The period prs_calc_mole_fractions has to cover: the recalc's own, widened to the samples bracketed by standards
    outside it whose smoothing changes (a segment that runs past the period's ends is smoothed and written whole).
    Call it before write_interp, which it compares with."""
    start, end = pd.Timestamp(start), pd.Timestamp(end)
    out = data[(data.analysis_datetime < start) | (data.analysis_datetime > end)]
    if out.empty:
        return start, end
    d = out.merge(lw.stored(db, list(zip(out.analysis_num, out.parameter_num))),
                  on=['analysis_num', 'parameter_num'], how='left')
    old = pd.to_numeric(d['stored_response'], errors='coerce')
    old = old.where(old > -999)
    new = pd.to_numeric(d['interp_response'], errors='coerce')
    same = (old.isna() & new.isna()) | ((new / old - 1).abs() <= 1e-6)
    t = d.loc[~same, 'analysis_datetime']
    if t.empty:
        return start, end
    if t.min() < start:
        start = neighbor_std(db, inst_num, t.min(), True) or t.min()
    if t.max() > end:
        end = neighbor_std(db, inst_num, t.max(), False) or pd.Timestamp.utcnow().tz_localize(None)
    return start, end


def compare(db, data):
    """Per compound: standards, segments, and how far the new values are from the stored ones."""
    st = lw.stored(db, list(zip(data.analysis_num, data.parameter_num)))
    d = data.merge(st, on=['analysis_num', 'parameter_num'], how='left')
    d['stored_response'] = pd.to_numeric(d['stored_response'], errors='coerce')
    d.loc[d.stored_response <= -999, 'stored_response'] = np.nan
    d['rel'] = (d.interp_response / d.stored_response - 1).abs()
    out = d.groupby('parameter_num').agg(
        standards=('analysis_num', 'size'),
        segments=('interpolation_tag', lambda s: int((s.fillna('') != '').sum())),
        unsmoothed=('interp_response', lambda s: int(s.isna().sum())),
        new=('stored_response', lambda s: int(s.isna().sum())),
        changed=('rel', lambda s: int((s > 1e-6).sum())),
        max_rel=('rel', 'max')).reset_index()
    return out


def recalc(db, inst_num, start, end, pnum=-1, quick=False, insert=False, log=print):
    """One instrument's recalc.  Returns (smoothed standards, downgrades)."""
    t0 = time.time()
    s, e = _sql_time(start), _sql_time(end)
    log(f'{INSTS.get(inst_num, inst_num)} (inst {inst_num}) {s} to {e}, pnum {pnum if pnum != -1 else "all"}'
        + ('' if insert else ' (report only, nothing written)'))
    if insert:
        data = call_result(db, 'CALL hats.prs_fetch_blank_corrected_standards(%s, %s, %s, %s, %s)',
                           [s, e, int(pnum), 1 if quick else 0, int(inst_num)])
        if data is None:
            data = pd.DataFrame(columns=['analysis_num', 'parameter_num', 'analysis_datetime', 'corrected_response',
                                         'corrected_pressure', 'interpolation_tag'])
        for c in ('corrected_response', 'corrected_pressure'):
            data[c] = pd.to_numeric(data[c], errors='coerce')
        data['analysis_datetime'] = pd.to_datetime(data['analysis_datetime'])
        log(f'  fetched {len(data)} standards ({time.time() - t0:.0f} s)')
    else:
        data = lw.fetch_standards(db, inst_num, start, end, pnum)
        log(f'  {len(data)} standards')
    if data.empty:
        log('  no usable standards: smoothing and mole fractions not recalculated')
        return data, []
    data['interpolation_tag'] = data['interpolation_tag'].fillna('').astype(str).str.strip()
    carried = lw.carry_in_tags(db, inst_num, data)
    for (a, p), flag in sorted(carried.items()):
        log(f'  analysis {a} pnum {p}: first standard, smoothed with its segment\'s {flag}')
    moved = lw.apply_sample_tags(db, inst_num, data)
    by_sample = {}
    for (a, p), (sa, st) in moved.items():
        by_sample.setdefault((sa, st, a), []).append(p)
    for (sa, st, a), ps in sorted(by_sample.items()):
        log(f'  analysis {sa}: S tag on a sample ({_sql_time(st)}), its segment starts at standard {a} '
            f'({len(ps)} pnum{"s" if len(ps) != 1 else ""})')
    data, downgrades = lw.smooth_standards(data)
    # a short segment's S tag is changed where it is: on the sample for a segment started on one
    downgrades = [(moved[(a, p)][0] if (a, p) in moved else a, p, old, new)
                  for a, p, old, new in downgrades if (a, p) not in carried]
    mf_s, mf_e = mf_period(db, inst_num, start, end, data)
    if (mf_s, mf_e) != (pd.Timestamp(start), pd.Timestamp(end)):
        log(f'  mole fractions from {_sql_time(mf_s)} to {_sql_time(mf_e)}: smoothing outside the period changed')
    if insert:
        write_interp(db, data, log)
        retag_short_segments(db, downgrades, log)
        t1 = time.time()
        call_result(db, "CALL hats.callProcForPeriod('prs_calc_mole_fractions', %s, %s, %s, 1, %s)",
                    [_sql_time(mf_s), _sql_time(mf_e), int(pnum), int(inst_num)])
        log(f'  prs_calc_mole_fractions done ({time.time() - t1:.0f} s); total {time.time() - t0:.0f} s')
    else:
        for anum, p, old, new in downgrades:
            log(f'  would change analysis {anum} pnum {p}: {old} -> {new} (segment shorter than its span)')
    return data, downgrades


# What prs_update_std_mole_fractions would write, compared with what is stored, per compound (its joins, read only).
RECALIB_REPORT_SQL = """
SELECT x.parameter_num, COUNT(*) AS n_values, SUM(x.new IS NULL) AS no_assignment,
       SUM(x.new IS NOT NULL AND (x.old IS NULL OR ROUND(x.new, 4) <> x.old)) AS changed,
       AVG(CASE WHEN x.old > 0 AND x.new > 0 THEN ABS(x.new / x.old - 1) END) AS mean_rel,
       MAX(CASE WHEN x.old > 0 AND x.new > 0 THEN ABS(x.new / x.old - 1) END) AS max_rel
FROM (SELECT cr.parameter_num, mf.C_reported AS old,
             CASE WHEN s.serial_number IS NULL THEN NULL
                  WHEN cr.RL_reported IS NULL OR cr.RL_reported = -999.999 THEN -999.999
                  WHEN s.tzero = 0 THEN cr.RL_reported * s.coef0
                  ELSE cr.RL_reported * (s.coef0 + s.coef1 * (tmp.f_dt2dec(a.analysis_datetime) - s.tzero)
                                         + s.coef2 * POW(tmp.f_dt2dec(a.analysis_datetime) - s.tzero, 2)) END AS new
      FROM hats.relative_ratio cr
      JOIN hats.analysis a ON a.num = cr.analysis_num
      LEFT JOIN hats.scale_assignments_view s ON s.serial_number = a.std_serial_num AND s.parameter_num = cr.parameter_num
           AND s.current_assignment = 1 AND s.current_scale = 1 AND a.analysis_datetime >= s.start_date
           AND a.analysis_datetime < CASE WHEN s.end_date < '9999-12-31' THEN DATE_ADD(s.end_date, INTERVAL 1 DAY)
                                          ELSE s.end_date END
      LEFT JOIN hats.mole_fractions mf ON mf.analysis_num = cr.analysis_num AND mf.parameter_num = cr.parameter_num
      WHERE a.inst_num = %s AND a.analysis_datetime >= %s AND a.analysis_datetime < %s {pnum}) x
GROUP BY x.parameter_num ORDER BY x.parameter_num"""


def recalibrate(db, inst_num, start, end, pnum=-1, insert=False, log=print):
    """DataQC's Recalibrate for one instrument: mole fractions from the stored relative ratios and the current tank
    assignments.  insert: write (the caller holds the hats.prs_recalc lock); else the report (a DataFrame)."""
    t0 = time.time()
    s, e = _sql_time(start), _sql_time(end)
    log(f'{INSTS.get(inst_num, inst_num)} (inst {inst_num}) recalibrate {s} to {e}, pnum {pnum if pnum != -1 else "all"}'
        + ('' if insert else ' (report only, nothing written)'))
    if insert:
        call_result(db, "CALL hats.callProcForPeriod('prs_update_std_mole_fractions', %s, %s, %s, 1, %s)",
                    [s, e, int(pnum), int(inst_num)])
        log(f'  prs_update_std_mole_fractions done ({time.time() - t0:.0f} s)')
        return None
    rows = db.doquery(RECALIB_REPORT_SQL.format(pnum='AND cr.parameter_num = %s' if pnum != -1 else ''),
                      [int(inst_num), s, e] + ([int(pnum)] if pnum != -1 else [])) or []
    rep = pd.DataFrame(rows, columns=['parameter_num', 'n_values', 'no_assignment', 'changed', 'mean_rel', 'max_rel'])
    for c in ('n_values', 'no_assignment', 'changed'):
        rep[c] = pd.to_numeric(rep[c]).fillna(0).astype(int)
    for c in ('mean_rel', 'max_rel'):
        rep[c] = pd.to_numeric(rep[c])
    log(f'  report ({time.time() - t0:.0f} s)')
    return rep


def recalibrate_period(db, start, end, pnum=-1, insts=None, wait=0, log=print):
    """recalibrate(..., insert=True) for each instrument with data in the period (or insts), under the hats.prs_recalc
    lock.  Raises Busy when another recalc keeps it longer than wait seconds."""
    if not db_lock(db, wait):
        raise Busy('another PRS recalc is running (a Load page job or Recalc now); try again shortly')
    try:
        for inst in insts or instruments_in(db, start, end):
            recalibrate(db, inst, start, end, pnum, insert=True, log=log)
    finally:
        db_unlock(db)


def main():
    import logos_dates
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--inst', type=int, choices=sorted(INSTS), action='append',
                   help='58 (PR1) or 238 (PR2); repeat for both (default: those with data in the period)')
    p.add_argument('-p', '--pnum', type=int, default=-1, help='parameter_num (default all)')
    p.add_argument('--quick', action='store_true',
                   help="re-bracket only flagged blanks/standards (DataQC's quick mode; default: all, as the daily run)")
    p.add_argument('--recalibrate', action='store_true',
                   help="DataQC's Recalibrate: mole fractions from the stored relative ratios x the current tank "
                        "assignments, no smoothing")
    p.add_argument('-i', '--insert', action='store_true', help='write to the database (default: report only)')
    p.add_argument('-v', '--verbose', action='store_true', help='report every compound, not only those that change')
    p.add_argument('--no-lock', action='store_true', help="don't take the 'pr1' lock (the caller holds it: prs_ingest.py)")
    logos_dates.add_range_args(p)
    a = p.parse_args()
    insts = a.inst
    start, end = logos_dates.resolve(a, inst_start=lw.INST_START[min(insts)] if insts else lw.INST_START[58])
    db = lw._db()
    insts = insts or instruments_in(db, start, end)
    if not insts:
        print('no PR1/PR2 data in that period')
        return
    lock = None
    if a.insert and not a.no_lock:
        import logos_lock
        lock = logos_lock.acquire('pr1')
    try:
        if a.recalibrate:
            if a.insert:
                recalibrate_period(db, start, end, a.pnum, insts, wait=3600)
                return
            for inst in insts:
                rep = recalibrate(db, inst, start, end, a.pnum)
                names = {int(r['param_num']): r['display_name'] for r in db.doquery(
                    'SELECT param_num, display_name FROM hats.analyte_list WHERE inst_num = %s', [inst]) or []}
                rep.insert(1, 'analyte', rep.parameter_num.map(names))
                show = rep if a.verbose else rep[rep.changed > 0]
                pd.set_option('display.width', 200)
                pd.set_option('display.max_rows', 500)
                if not show.empty:
                    print(show.to_string(index=False))
                print(f'  {int(rep.changed.sum())} of {int(rep.n_values.sum())} values would change; '
                      f'{int(rep.no_assignment.sum())} have no current assignment for their standard (left as they are)')
            return
        if a.insert:
            recalc_period(db, start, end, a.pnum, insts, a.quick, wait=3600)
            return
        for inst in insts:
            data, _ = recalc(db, inst, start, end, a.pnum, a.quick, a.insert)
            if not data.empty:
                rep = compare(db, data)
                names = {int(r['param_num']): r['display_name'] for r in db.doquery(
                    'SELECT param_num, display_name FROM hats.analyte_list WHERE inst_num = %s', [inst]) or []}
                rep.insert(1, 'analyte', rep.parameter_num.map(names))
                show = rep if a.verbose else rep[(rep.changed > 0) | (rep.new > 0)]
                pd.set_option('display.width', 200)
                pd.set_option('display.max_rows', 500)
                if not show.empty:
                    print(show.to_string(index=False))
                print(f'  {int(rep.changed.sum())} of {int(rep.standards.sum())} standards would change by more '
                      f'than 1e-6 (relative); {int(rep.new.sum())} have no stored value')
    finally:
        if lock:
            lock.close()


if __name__ == '__main__':
    main()
