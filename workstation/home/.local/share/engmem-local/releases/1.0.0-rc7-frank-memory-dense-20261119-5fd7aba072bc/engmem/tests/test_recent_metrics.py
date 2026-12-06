import unittest

from engmem.bridge import Metrics


class RecentMetrics(unittest.TestCase):
    def test_lifetime_failures_remain_while_recent_window_tracks_recovery(self):
        m = Metrics()
        for _ in range(20):
            m.add('auto', 1400, 'unavailable', 'deadline', 0, 'recall_deadline')
        for _ in range(200):
            m.add('auto', 100, 'available', 't1', 800)
        value = m.snapshot()
        self.assertEqual(value['counts']['status:unavailable'], 20)
        self.assertEqual(value['recent']['n'], 200)
        self.assertEqual(value['recent']['response_availability'], 1)
        self.assertEqual(value['recent']['unavailable_reasons'], {})
        self.assertNotEqual(value['unavailable_rate'], 0)

    def test_empty_is_a_response_but_not_a_hit_and_partial_is_visible(self):
        m = Metrics()
        for status, reason in [('available', None), ('partial', None), ('empty', None), ('unavailable', 'owner_scope_unavailable')]:
            m.add('auto', 50, status, 't1', 100, reason)
        r = m.snapshot()['recent']
        self.assertEqual(r['hit_rate'], .5)
        self.assertEqual(r['response_availability'], .75)
        self.assertEqual(r['counts']['partial'], 1)
        self.assertEqual(r['unavailable_reasons'], {'owner_scope_unavailable': 1})

    def test_no_samples_does_not_claim_full_availability(self):
        self.assertIsNone(Metrics().snapshot()['recent']['response_availability'])
