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
import re
import sys
import time

sys.path.insert(0, '/ccg/src/db/db_utils')

COMMENT_MAX = 255
TAG_LIST_TTL = 600          # seconds: a tag added to ccgg.tag_view shows up within this long in a long-running service
_tag_list = {'at': 0.0, 'tags': None}


def tag_list(db):
    """[{tag_num, flag, name, section, reject, interpolation}] in DataQC's order (cached TAG_LIST_TTL seconds)."""
    if _tag_list['tags'] is not None and time.time() - _tag_list['at'] < TAG_LIST_TTL:
        return _tag_list['tags']
    rows = db.doquery('SELECT tag_num, flag, display_name, group_name, reject, hats_interpolation '
                      'FROM ccgg.tag_view WHERE hats_perseus = 1 AND automated != 1 ORDER BY hats_sort') or []
    tags = [{'tag_num': int(r['tag_num']), 'flag': r['flag'] or '', 'name': r['display_name'] or '',
             'section': r['group_name'] or '', 'reject': int(r['reject'] or 0),
             'interpolation': int(r['hats_interpolation'] or 0)} for r in rows]
    if tags:
        _tag_list.update(at=time.time(), tags=tags)
    return tags


def interpolation_tags(db):
    """The S tags' tag_nums."""
    return {t['tag_num'] for t in tag_list(db) if t['interpolation']}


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


# Short names the generic shortening gets wrong or leaves long (tag_num: name).
SHORT_NAMES = {
    279: 'Poor agreement between repeat measurements',
    282: 'Known measurement problem', 284: 'Known measurement problem',
    12: 'Known collection problem', 13: 'Known collection problem',
    141: 'Unknown measurement problem', 142: 'Unknown measurement problem',
    17: 'Unknown collection problem', 18: 'Unknown collection problem',
    91: 'Air from an interior space',
    183: 'Measured by an external program first',
    99: 'Suspect interference (low sensitivity)', 100: 'Suspect interference (low sensitivity)',
    44: 'MS filament problem', 45: 'MS filament problem',
    62: 'Water breakthrough', 135: 'Incorrect net sample pressure', 136: 'Incorrect net sample pressure',
    292: 'Temporary tag (comparisons, other projects)', 301: 'Value on unknown or obsolete scale',
    302: 'Value converted to current scale', 161: 'High humidity in sample', 1: 'Unknown (legacy selection tag)',
    170: 'Known storage effects (R: not corrected, I: corrected)', 299: 'Analytical methods test',
    16: 'Collection methods test', 118: 'Contamination during analysis',
    8: 'Contamination during collection or storage', 283: 'Outside optimal transfer timings', 285: 'Outside optimal transfer timings',
    57: 'Retention time problem', 293: 'Also measured by another lab',
}
COMMENT_TAGS = (281, 37, 22)        # '0' tags: a comment with no flag (281 is the one written for an untagged point)
SAMPLE_TYPES = (1, 3, 4, 5)         # Perseus_Instrument.SAMPLE_TYPE_NUM: HATS, CCGG, test, PFP (collection issues apply)
_TRAIL = re.compile(r'\s*(,|;|\.\s|\(|\bthat\b|\bwhich\b|\bsuch as\b|\bresults?\b|\bbias likely\b|\bdata\b|'
                    r'\bnot used\b|\bsee comments?\b|\bflask results\b|\*may\*).*$', re.I)


def full_name(name):
    """The dictionary text without the '(A..) ' flag prefix, ' [282]' and the '0 - ' of comment tags."""
    name = re.sub(r'^\s*\([^)]*\)\s*', '', name or '')
    name = re.sub(r'\s*\[\d+\]\s*$', '', name).strip()
    return re.sub(r'^\d+\s*-\s*', '', name)


def short_name(tag):
    """A few words for the panel: the text up to its first comma, bracket or 'results ...' clause (the R/I column
    already says how badly results are affected)."""
    if tag['tag_num'] in SHORT_NAMES:
        return SHORT_NAMES[tag['tag_num']]
    return _auto_short(tag)


def _auto_short(tag):
    full = full_name(tag['name'])
    short = _TRAIL.sub('', full).strip(' .,-')
    return short if len(short) >= 6 else full


def _key(s):
    return re.sub(r'[^a-z]', '', s.lower())


def panel(tags, usage=None):
    """The compact Multi-Tag panel's data: tag rows that pair a reject tag with its information partner (same letter,
    upper/lower case, same short name), children under their parent, and the interpolation and comment tags apart.

    {'smoothing': [[tag_num, flag, label, full name]], 'comment_tags': [...],
     'rows': [{'id', 'section', 'letter', 'name', 'r', 'i', 'rfull', 'ifull', 'parent', 'use'}]}
    usage: {tag_num: analyses tagged lately}, summed per row ('use') for the page's Common list."""
    import difflib
    usage = usage or {}
    smoothing, rows, parents = [], [], {}
    for t in tags:
        if t['interpolation']:
            m = re.search(r'(\d+) point span', t['name'])
            smoothing.append([t['tag_num'], t['flag'], f"{m.group(1)}" if m else '2-pt', full_name(t['name'])])
            continue
        if t['tag_num'] in COMMENT_TAGS or t['flag'] == '0':
            continue
        section = section_of(t['section'])
        child = t['name'].startswith(' ')
        letter = t['flag'].upper()
        kind = 'r' if t['reject'] else 'i'
        name, key = short_name(t), _key(_auto_short(t))      # shown; matched (hand names would break the match)
        if child:
            parent = parents.get((section, letter))
            siblings = [r for r in rows if r['parent'] == (parent['id'] if parent else None) and r['section'] == section
                        and r['letter'] == letter] if parent else []
        else:
            parent, siblings = None, [r for r in rows if r['parent'] is None and r['section'] == section
                                      and r['letter'] == letter]
        # the partner row: same letter and place, the other kind still free, a matching name
        best, score = None, 0.0
        for r in siblings:
            if r[kind]:
                continue
            s = difflib.SequenceMatcher(None, r['key'], key).ratio()
            if s > score:
                best, score = r, s
        if best is not None and (score >= 0.8 or not child):
            best[kind], best[kind + 'full'] = t['tag_num'], full_name(t['name'])
            best['use'] += int(usage.get(t['tag_num'], 0))
            continue
        row = {'id': len(rows), 'section': section, 'letter': letter, 'name': name, 'key': key, 'r': 0, 'i': 0, 'rfull': '',
               'ifull': '', 'parent': parent['id'] if parent else None, 'use': int(usage.get(t['tag_num'], 0))}
        row[kind], row[kind + 'full'] = t['tag_num'], full_name(t['name'])
        rows.append(row)
        if not child and (section, letter) not in parents:
            parents[(section, letter)] = row
    for r in rows:
        del r['key']
    return {'smoothing': smoothing, 'comment_tags': list(COMMENT_TAGS), 'sample_types': list(SAMPLE_TYPES), 'rows': rows}


def usage(db, years=5):
    """{tag_num: PR1/PR2 analyses carrying it} over the last years (~5 s: cache it)."""
    rows = db.doquery('SELECT f.tag_num, COUNT(DISTINCT f.analysis_num) n FROM hats.flags_internal f '
                      'JOIN hats.analysis a ON a.num = f.analysis_num WHERE a.inst_num IN (58, 238) '
                      'AND a.analysis_datetime >= NOW() - INTERVAL %s YEAR GROUP BY f.tag_num', [int(years)]) or []
    return {int(r['tag_num']): int(r['n']) for r in rows}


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


def measured_by(db, anums):
    """{analysis_num: {parameter_num, ...}}: the compounds each analysis has raw data for (PR1 and PR2, and PR1 over the
    years, measure different sets)."""
    out = {int(a): set() for a in anums}
    for r in db.doquery(f'SELECT DISTINCT analysis_num a, parameter_num p FROM hats.raw_data '
                        f'WHERE analysis_num IN ({_in(anums)})') or []:
        out[int(r['a'])].add(int(r['p']))
    return out


def measured_compounds(db, anums):
    """The parameter_nums any of the analyses has raw data for."""
    return sorted(set().union(*measured_by(db, anums).values()))


def apply_measured(db, anums, pnums, tag_num, comment=None):
    """apply_tag() on each analysis for only those of pnums it measured (Copy Tags to every compound).  comment: set
    where the tag has none yet (fill_comment).  Returns the rows written."""
    groups = {}
    for a, have in measured_by(db, anums).items():
        ps = frozenset(have & set(int(p) for p in pnums))
        if ps:
            groups.setdefault(ps, []).append(a)
    n = 0
    for ps, ans in groups.items():
        n += apply_tag(db, ans, ps, tag_num)
        if comment:
            fill_comment(db, ans, ps, tag_num, comment)
    return n


def fill_comment(db, anums, pnums, tag_num, comment):
    """Put the comment on the tag where it has none (a copied tag takes its source's comment, keeping any already there)."""
    anums, pnums = _pairs(anums, pnums)
    c = str(comment or '').strip()[:COMMENT_MAX]
    if c:
        db.doquery(f"UPDATE hats.flags_internal SET comment = %s WHERE analysis_num IN ({_in(anums)}) "
                   f"AND parameter_num IN ({_in(pnums)}) AND tag_num = %s AND (comment IS NULL OR comment = '')",
                   [c, int(tag_num)])


def usual_spans(db, inst_num, before, pnums, years=1):
    """{pnum: flag}: the smoothing span (S1-S5; S0 breaks don't count) each compound was given most often in the
    years before the time, the most recent of those on a tie: the span it goes back to when a new segment starts."""
    rows = db.doquery(f"""SELECT fi.parameter_num p, td.flag, a.analysis_datetime t
                          FROM hats.flags_internal fi JOIN ccgg.tag_dictionary td ON td.num = fi.tag_num
                          JOIN hats.analysis a ON a.num = fi.analysis_num
                          WHERE td.hats_interpolation = 1 AND td.flag != 'S0' AND a.inst_num = %s
                            AND a.analysis_datetime < %s AND a.analysis_datetime >= %s - INTERVAL %s YEAR
                            AND fi.parameter_num IN ({_in(pnums)})
                          ORDER BY a.analysis_datetime""", [int(inst_num), str(before), str(before), int(years)]) or []
    count, last = {}, {}
    for i, r in enumerate(rows):
        key = (int(r['p']), r['flag'])
        count[key] = count.get(key, 0) + 1
        last[key] = i
    out = {}
    for (p, f), n in count.items():
        best = out.get(p)
        if best is None or (n, last[(p, f)]) > (count[(p, best)], last[(p, best)]):
            out[p] = f
    return out


def new_segment(db, anums, flag=None, default='S1'):
    """Start a new sensitivity segment at the analyses on every compound they measured, as PRS does at an instrument
    event: flag ('S0' for a break, or any S flag) on all of them, or flag None = each compound's usual span
    (usual_spans before the earliest analysis; default for a compound with none).  Any other S tag on those points
    is replaced (apply_tag).  Returns {flag: [pnums]}."""
    anums, _ = _pairs(anums, [0])
    pnums = measured_compounds(db, anums)
    if not pnums:
        raise ValueError('no compounds measured on those analyses')
    tags = {t['flag']: t for t in tag_list(db) if t['interpolation']}
    if flag is not None:
        if flag not in tags:
            raise ValueError(f'{flag} is not an S tag')
        groups = {flag: pnums}
    else:
        r = db.doquery(f'SELECT inst_num, MIN(analysis_datetime) t FROM hats.analysis WHERE num IN ({_in(anums)}) '
                       'GROUP BY inst_num') or []
        if len(r) != 1:
            raise ValueError('pick points of one instrument (PR1 or PR2) for a new segment')
        usual = usual_spans(db, int(r[0]['inst_num']), r[0]['t'], pnums)
        groups = {}
        for p in pnums:
            groups.setdefault(usual.get(p, default), []).append(p)
    for f, ps in sorted(groups.items()):
        apply_tag(db, anums, ps, tags[f]['tag_num'])
    return groups


def comment_points(db, anums, pnums, comment):
    """A comment on analyses x compounds: set on every tag they carry; a point with no tag gets tag 281 ('No tag, just
    a comment') to hold it.  An empty comment clears the comments and removes the comment-only tags (281, 37, 22).
    Returns the number of points given tag 281."""
    anums, pnums = _pairs(anums, pnums)
    c = str(comment or '').strip()[:COMMENT_MAX]
    set_comment(db, anums, pnums, c)
    if not c:
        db.doquery(f'DELETE FROM hats.flags_internal WHERE analysis_num IN ({_in(anums)}) '
                   f'AND parameter_num IN ({_in(pnums)}) AND tag_num IN ({_in(COMMENT_TAGS)})')
        return 0
    have = {(int(r['a']), int(r['p'])) for r in db.doquery(
        f'SELECT DISTINCT analysis_num a, parameter_num p FROM hats.flags_internal WHERE analysis_num IN ({_in(anums)}) '
        f'AND parameter_num IN ({_in(pnums)})') or []}
    bare = 0
    for p in pnums:
        mine = [a for a in anums if (a, p) not in have]
        if mine:
            bare += apply_tag(db, mine, [p], COMMENT_TAGS[0], c)
    return bare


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
