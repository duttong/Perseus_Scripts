#!/usr/bin/env python3
"""PRS (Perseus PR1/PR2) tags in hats.flags_internal, with DataQC's rules (create_Flag_species_interface.m).

- The tags offered: ccgg.tag_view WHERE hats_perseus = 1 AND automated != 1 ORDER BY hats_sort, in sections by
  group_name.  A tag added there shows up without a code change.
- One row per analysis and compound: (analysis_num, parameter_num, tag_num) is unique, iflag = the tag's flag.
  Applying a tag that is already there updates its comment.
- An interpolation tag (hats_interpolation = 1: S0-S5) first removes any other interpolation tag of those analyses
  and compounds, so each has at most one.
- After a change, hats.calibrations is rebuilt with prs_calibrations_update(start, end, pnum or -1, inst) for the
  tagged tank runs (the procedure reads only sample_type 'tank'); nothing when no tank run was tagged.

Mole fractions do not change with a tag: a reject tag on a standard, or an S tag, takes effect at the next
recalculation (prs_recalc.py, or DataQC's Recalc / its daily run).  prs_data_view's rejected follows at once.

    prs_tags.py list            the tag list, by section
"""

import os
import sys

sys.path.insert(0, '/ccg/src/db/db_utils')

COMMENT_MAX = 255


def tag_list(db):
    """[{tag_num, flag, name, section, reject, interpolation}] in DataQC's order."""
    rows = db.doquery('SELECT tag_num, flag, display_name, group_name, reject, hats_interpolation '
                      'FROM ccgg.tag_view WHERE hats_perseus = 1 AND automated != 1 ORDER BY hats_sort') or []
    return [{'tag_num': int(r['tag_num']), 'flag': r['flag'] or '', 'name': r['display_name'] or '',
             'section': r['group_name'] or '', 'reject': int(r['reject'] or 0),
             'interpolation': int(r['hats_interpolation'] or 0)} for r in rows]


def section_of(group_name):
    """A tag's section: its group_name without the program in front.  The group names mix programs within one
    list (a 'HATS Measurement issues' parent tag with 'Perseus Measurement issues' children), so they are merged."""
    g = (group_name or '').strip()
    for prefix in ('Perseus ', 'HATS ', 'CCGG '):
        if g.startswith(prefix):
            return g[len(prefix):].capitalize()
    return g


def tag_layout(tags):
    """[[section, [tag, ...]], ...]: sections in order of first appearance, tags in hats_sort order within each
    (child tags are the ones whose name is indented)."""
    order, by = [], {}
    for t in tags:
        s = section_of(t['section'])
        if s not in by:
            order.append(s)
            by[s] = []
        by[s].append(t)
    return [[s, by[s]] for s in order]


def _tag(db, tag_num):
    for t in tag_list(db):
        if t['tag_num'] == int(tag_num):
            return t
    raise ValueError(f'tag {tag_num} is not a Perseus tag that can be set by hand')


def _pairs(anums, pnums):
    anums = sorted({int(a) for a in anums})
    pnums = sorted({int(p) for p in pnums})
    if not anums or not pnums:
        raise ValueError('no points or no compounds')
    return anums, pnums


def _in(nums):
    return ','.join(str(int(n)) for n in nums)


def apply_tag(db, anums, pnums, tag_num, comment=None):
    """Put a tag on analyses x compounds.  comment None keeps the comment a re-applied tag already has ('' clears
    it; DataQC always overwrites).  Returns the number of rows written."""
    tag = _tag(db, tag_num)
    anums, pnums = _pairs(anums, pnums)
    if tag['interpolation']:
        db.doquery(f"""DELETE FROM hats.flags_internal WHERE analysis_num IN ({_in(anums)})
                       AND parameter_num IN ({_in(pnums)}) AND tag_num != %s
                       AND tag_num IN (SELECT tag_num FROM ccgg.tag_view WHERE hats_interpolation = 1)""",
                   [tag['tag_num']])
    c = None if comment is None else str(comment).strip()[:COMMENT_MAX]
    rows = [(a, p, tag['flag'], c or '', tag['tag_num']) for a in anums for p in pnums]
    update = 'iflag = VALUES(iflag)' + ('' if c is None else ', comment = VALUES(comment)')
    sql = ('INSERT INTO hats.flags_internal (analysis_num, parameter_num, iflag, comment, tag_num) '
           f'VALUES (%s, %s, %s, %s, %s) ON DUPLICATE KEY UPDATE {update}')
    for i in range(0, len(rows), 5000):
        db.doquery(sql, rows[i:i + 5000], multiInsert=True)
    return len(rows)


def remove_tag(db, anums, pnums, tag_num):
    """Take a tag off analyses x compounds (any Perseus tag that can be set by hand)."""
    tag = _tag(db, tag_num)
    anums, pnums = _pairs(anums, pnums)
    return db.doquery(f'DELETE FROM hats.flags_internal WHERE analysis_num IN ({_in(anums)}) '
                      f'AND parameter_num IN ({_in(pnums)}) AND tag_num = %s', [tag['tag_num']])


def set_comment(db, anums, pnums, comment):
    """Set the comment on every tag the analyses x compounds carry (empty clears it)."""
    anums, pnums = _pairs(anums, pnums)
    c = str(comment or '').strip()[:COMMENT_MAX]
    return db.doquery(f'UPDATE hats.flags_internal SET comment = %s WHERE analysis_num IN ({_in(anums)}) '
                      f'AND parameter_num IN ({_in(pnums)})', [c])


def update_calibrations(db, anums, pnums):
    """prs_calibrations_update for the tagged tank runs: one call per instrument over their time span, for the
    compound (or -1 = all when several), as DataQC.  Returns the calls made."""
    anums, pnums = _pairs(anums, pnums)
    runs = db.doquery(f"""SELECT inst_num, MIN(analysis_datetime) AS s, MAX(analysis_datetime) AS e,
                                 SUM(sample_type = 'tank') AS n_tank
                          FROM hats.analysis WHERE num IN ({_in(anums)}) GROUP BY inst_num""") or []
    pnum = pnums[0] if len(pnums) == 1 else -1
    calls = []
    for r in runs:
        if int(r['n_tank'] or 0) == 0:
            continue
        args = [str(r['s']), str(r['e']), pnum, int(r['inst_num'])]
        db.doquery('CALL hats.prs_calibrations_update(%s, %s, %s, %s)', args)
        calls.append(args)
    return calls


def main():
    import argparse
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('cmd', choices=['list'])
    p.parse_args()
    import db_conn
    for section, tags in tag_layout(tag_list(db_conn.HATS_ng())):
        print(f'{section}:')
        for t in tags:
            print(f"  {t['tag_num']:4d} {t['flag']:3s} {'R' if t['reject'] else ' '} {t['name'][:90]}")


if __name__ == '__main__':
    main()
