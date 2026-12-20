import json
import unittest
from unittest.mock import patch

from scripts.cve_watch import github


class AdvisoryFeed(unittest.TestCase):
    @patch('scripts.cve_watch.subprocess.check_output')
    def test_cursor_pages(self, run):
        first = dict(ghsa_id='GHSA-1', summary='other')
        match = dict(ghsa_id='GHSA-2', summary='prompt injection', cve_id='CVE-2026-12345')
        run.return_value = json.dumps([[first], [match], []])
        self.assertEqual([key for key, _ in github('2026-12-06')], [match['cve_id']])
        run.assert_called_once()
        args = run.call_args.args[0]
        self.assertIn('--paginate', args)
        self.assertIn('--slurp', args)
        self.assertNotIn('&page=', args[-1])
        run.return_value = json.dumps([[first], [first]])
        with self.assertRaisesRegex(ValueError, 'repeated page'):
            list(github('2026-12-06'))
