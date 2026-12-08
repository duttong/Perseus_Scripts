import unittest
import warnings
from unittest.mock import Mock

import pandas as pd

from pr1_gcwerks2db import PRS_db


class StandardsTests(unittest.TestCase):
    def setUp(self):
        self.loader = PRS_db.__new__(PRS_db)
        self.loader.instrument_history = [
            (pd.Timestamp('2015-06-01'), 58),
            (pd.Timestamp('2026-04-23'), 238),
        ]
        self.rows = [
            dict(num=63, serial_number='DT0049843', std_ID='DT0049843', inst_num=58),
            dict(num=67, serial_number='ALM-066000', std_ID='ALM-066000', inst_num=58),
            dict(num=68, serial_number='ALM-066000', std_ID='ALM-066000', inst_num=238),
        ]
        self.loader.db = Mock()
        self.loader.db.doquery.return_value = self.rows

    def test_duplicate_ids_resolve_by_instrument_without_warning(self):
        with warnings.catch_warnings():
            warnings.simplefilter('error')
            self.assertEqual(self.loader.prs_standards(58)['ALM-066000'][0], 67)
            self.assertEqual(self.loader.prs_standards(238)['ALM-066000'][0], 68)
        self.assertEqual(self.loader.pr1_standards()['ALM-066000'][0], 67)

    def test_assignment_across_instrument_transition_and_unknown_id(self):
        df = pd.DataFrame({
            'time': ['2026-04-22 23:59:59', '2026-04-23 00:00:00',
                     '2026-11-01', '2026-11-02'],
            'standard': ['ALM-066000', 'ALM-066000', 'DT0049843', 'missing'],
        })
        self.loader.assign_standards(df)
        self.assertEqual(df['standard_num'].tolist(), [67, 68, 63, 0])
        self.assertEqual(df['serial_num'].tolist(),
                         ['ALM-066000', 'ALM-066000', 'DT0049843', 'unknown'])

    def test_ambiguous_instrument_match_fails_explicitly(self):
        self.rows.append(dict(self.rows[1], num=69))
        with self.assertRaisesRegex(ValueError, 'ALM-066000.*58'):
            self.loader.prs_standards(58)

    def test_missing_instrument_match_fails_explicitly(self):
        with self.assertRaisesRegex(ValueError, 'ALM-066000.*999'):
            self.loader.prs_standards(999)

    def test_empty_table(self):
        self.loader.db.doquery.return_value = []
        self.assertEqual(self.loader.prs_standards(), {})


if __name__ == '__main__':
    unittest.main()
