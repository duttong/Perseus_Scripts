#!/usr/bin/env python3
"""PRS (Perseus PR1/PR2) Finalize: DataQC's Finalize (finalize_includes_RL_check_v2.m) in Python, and its undo.

hats.prs_calc_mole_fractions gives every new HATS, PFP and CCGG sample two preliminary tags in hats.flags_internal:
318 "Preliminary data, not ready for release" (a reject tag) and 319 "Preliminary data, may be ready for release"
(information).  prs_data_view's `rejected` counts 318 (`rejected_other_than_preliminary` does not), so data carrying
it reads as not released.

  finalize    delete 318 from the compounds' samples analysed in the period (every sample type, as DataQC); 319 stays
  unfinalize  put 318 back where 319 is and 318 is not: the rows the procedure tagged, finalized since

The tag numbers are looked up as the procedure does (ccgg.tag_view: hats_perseus = 1, prelim_data = 1, reject or not).
Without -i nothing is written: it reports, per compound, how many samples are preliminary (318) and how many are
finalized (319 without 318), and what the run would change.

    prs_finalize.py -s 2610 -e 2612 [-p 29,32] [-i]
    prs_finalize.py --unfinalize -s 2610 -e 2612 [-p 29] [-i]

Run with -i from the command line it holds the 'pr1' file lock (logos_lock.py, shared with prs_ingest.py, which runs
it for the LOGOS Load page's finalize / unfinalize jobs with --no-lock).
"""

import argparse
import os
import sys

import pandas as pd

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, _HERE)
sys.path.insert(1, os.path.dirname(_HERE))          # itxbin: logos_dates, logos_lock
sys.path.insert(0, '/ccg/src/db/db_utils')

INST_NUMS = (58, 238)                                # PR1, PR2
INST_START = '2014-01-01'


def _sql_time(t):
    return pd.Timestamp(t).strftime('%Y-%m-%d %H:%M:%S')


def prelim_tags(db):
    """(reject tag, information tag): 318 and 319, from ccgg.tag_view as hats.prs_calc_mole_fractions picks them."""
    def one(reject):
        rows = db.doquery('SELECT MIN(tag_num) AS t FROM ccgg.tag_view WHERE hats_perseus = 1 AND prelim_data = 1 '
                          f"AND reject {'=' if reject else '!='} 1") or []
        if not rows or rows[0]['t'] is None:
            raise RuntimeError(f"no PRS preliminary {'reject' if reject else 'information'} tag in ccgg.tag_view")
        return int(rows[0]['t'])
    return one(True), one(False)


def _where(start, end, pnums):
    sql = (f"a.inst_num IN ({','.join(map(str, INST_NUMS))}) AND a.analysis_datetime BETWEEN %s AND %s")
    params = [_sql_time(start), _sql_time(end)]
    if pnums:
        sql += f" AND f.parameter_num IN ({','.join(str(int(p)) for p in pnums)})"
    return sql, params


def report(db, start, end, pnums=None):
    """Per compound: samples in the period with 318 (preliminary) and with 319 but no 318 (finalized)."""
    rej, info = prelim_tags(db)
    where, params = _where(start, end, pnums)
    rows = db.doquery(f"""
        SELECT f.parameter_num,
               SUM(f.tag_num = {rej}) AS preliminary,
               SUM(f.tag_num = {info} AND NOT EXISTS (SELECT 1 FROM hats.flags_internal g
                   WHERE g.analysis_num = f.analysis_num AND g.parameter_num = f.parameter_num AND g.tag_num = {rej}))
                   AS finalized
        FROM hats.flags_internal f JOIN hats.analysis a ON a.num = f.analysis_num
        WHERE {where} AND f.tag_num IN ({rej}, {info})
        GROUP BY f.parameter_num""", params) or []
    rep = pd.DataFrame(rows, columns=['parameter_num', 'preliminary', 'finalized'])
    for c in rep.columns:
        rep[c] = pd.to_numeric(rep[c]).fillna(0).astype(int)
    names = {int(r['param_num']): r['display_name'] for r in db.doquery(
        f"SELECT param_num, display_name FROM hats.analyte_list WHERE inst_num IN ({','.join(map(str, INST_NUMS))})")
        or []}
    rep.insert(1, 'analyte', rep.parameter_num.map(names))
    return rep.sort_values('analyte', key=lambda s: s.fillna('').str.lower()).reset_index(drop=True)


def finalize(db, start, end, pnums=None, undo=False):
    """Delete 318 (undo: put it back where 319 is) for the compounds' samples analysed in the period."""
    rej, info = prelim_tags(db)
    where, params = _where(start, end, pnums)
    if undo:
        db.doquery(f"""
            INSERT IGNORE INTO hats.flags_internal (analysis_num, parameter_num, tag_num)
            SELECT f.analysis_num, f.parameter_num, {rej}
            FROM hats.flags_internal f JOIN hats.analysis a ON a.num = f.analysis_num
            WHERE {where} AND f.tag_num = {info}""", params)
    else:
        db.doquery(f"""
            DELETE f FROM hats.flags_internal f JOIN hats.analysis a ON a.num = f.analysis_num
            WHERE {where} AND f.tag_num = {rej}""", params)


def main():
    import logos_dates
    import ingest_common
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--unfinalize', action='store_true', help='put the 318 tags back (where 319 is)')
    p.add_argument('-p', '--pnum', default='all', metavar='LIST', help='parameter_nums, comma separated (default all)')
    p.add_argument('-i', '--insert', action='store_true', help='write to the database (default: report only)')
    p.add_argument('-v', '--verbose', action='store_true', help='list every compound, not only those that change')
    p.add_argument('--no-lock', action='store_true', help="don't take the 'pr1' lock (the caller holds it: prs_ingest.py)")
    logos_dates.add_range_args(p)
    a = p.parse_args()
    try:
        start, end = logos_dates.resolve(a, inst_start=INST_START)
        wanted = ingest_common.parse_params(a.pnum)
    except ValueError as e:
        p.error(str(e))
    start = start if start is not None else logos_dates.parse_start(INST_START)
    pnums = None if wanted is None else sorted({int(pn) for pn, _ in wanted})
    word = 'unfinalize' if a.unfinalize else 'finalize'
    change = 'finalized' if a.unfinalize else 'preliminary'
    print(f"PRS {word}: {_sql_time(start)} to {_sql_time(end)}, "
          f"{'every compound' if pnums is None else f'parameter {pnums[0]}' if len(pnums) == 1 else f'{len(pnums)} compounds'}",
          flush=True)

    import prs_lowess as lw
    db = lw._db()
    before = report(db, start, end, pnums)
    pd.set_option('display.width', 200)
    pd.set_option('display.max_rows', 500)
    show = before if a.verbose else before[before[change] > 0]
    if not show.empty:
        print(show.to_string(index=False))
    n = int(before[change].sum())
    if not a.insert:
        print(f'  {n} samples would be {word}d ({int(before.preliminary.sum())} preliminary, '
              f'{int(before.finalized.sum())} finalized now); -i to write')
        return
    if not n:
        print(f'  nothing to {word}')
        return
    lock = None
    if not a.no_lock:
        import logos_lock
        lock = logos_lock.acquire('pr1')
    try:
        finalize(db, start, end, pnums, undo=a.unfinalize)
    finally:
        if lock is not None:
            lock.close()
    after = report(db, start, end, pnums)
    left = int(after[change].sum())
    print(f'  {n - left} samples {word}d in {int((before[change] > 0).sum())} compounds'
          + (f'; {left} still {change}' if left else ''))


if __name__ == '__main__':
    main()
