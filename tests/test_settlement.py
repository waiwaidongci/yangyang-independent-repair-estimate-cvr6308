"""Regression tests for intake settlement, stamps and the ratio range."""
from concurrent.futures import ThreadPoolExecutor
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from service.application import Application
from service.domain import settlement, strategy, workflow
from service.errors import ServiceError


def counters(*rows):
    return [{'key': key, 'quotes': quotes, **({'signed': signed} if signed is not None else {})}
            for key, quotes, signed in rows]


class SettlementSetup:
    def start(self, quotes=(4, 4, 4), signed=(0, 0, 0), keys=('a', 'b', 'c')):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / 'settle.db', workflow.configure,
                               workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        self.keys = list(keys)
        self.quotes = list(quotes)
        self.signed = list(signed)

    def batch(self, notes, **extra):
        rows = [{'key': key, 'quotes': quote, 'signed': signed}
                for key, quote, signed in zip(self.keys, self.quotes, self.signed)]
        return {'counters': rows, 'notes': notes, **extra}

    def call(self, action, data):
        return self.app.dispatch(f'{action}-intake-settlement', data)[0]


class RatioRangeTests(unittest.TestCase):
    def test_third_covers_the_exact_ratio_at_three_decimals(self):
        bounds = strategy.ratio_range(1, 3)
        self.assertEqual((bounds['minimum_percent'], bounds['maximum_percent']), (33.333, 33.334))
        self.assertLessEqual(bounds['minimum_cvr'], 1 / 3)
        self.assertGreaterEqual(bounds['maximum_cvr'], 1 / 3)

    def test_every_ratio_is_covered_and_one_step_inward_would_miss(self):
        for total in range(1, 11):
            for received in range(total + 1):
                bounds = strategy.ratio_range(received, total)
                self.assertLessEqual(bounds['minimum_cvr'] * total, received + 1e-12)
                self.assertGreaterEqual(bounds['maximum_cvr'] * total, received - 1e-12)
                self.assertGreater((bounds['minimum_cvr'] + 1e-5) * total, received)
                self.assertLess((bounds['maximum_cvr'] - 1e-5) * total, received + 1e-12)

    def test_doubling_quotes_and_receipts_keeps_the_percentages(self):
        single = strategy.ratio_range(1, 3)
        doubled = strategy.ratio_range(2, 6)
        self.assertEqual((doubled['minimum_percent'], doubled['maximum_percent']),
                         (single['minimum_percent'], single['maximum_percent']))

    def test_ranking_shows_the_range_without_suspicion(self):
        counters = {'received': 1, 'declined': 2, 'awaiting': 0, 'sent': 3, 'unanswered': 0}
        bounds = strategy.maturity(counters)
        self.assertEqual((bounds['minimum_percent'], bounds['maximum_percent']), (33.333, 33.334))

    def test_pending_extends_the_upper_end(self):
        bounds = strategy.ratio_range(1, 3, 2)
        self.assertEqual(bounds['maximum_percent'], 100.0)


class SettlementTests(SettlementSetup, unittest.TestCase):
    def setUp(self):
        self.start()

    def test_bounds_come_with_a_settlement_at_each_end(self):
        report = self.call('plan', self.batch([
            {'id': 'n1', 'counters': ['a', 'b'], 'received': 2},
            {'id': 'n2', 'counters': ['b', 'c'], 'received': 1}]))
        for row in report['counters']:
            self.assertLessEqual(row['minimum'], row['maximum'])
            for witness in (row['minimum_witness'], row['maximum_witness']):
                self.assertIn(row['counter'], witness)
        for note in (('n1', 2), ('n2', 1)):
            key = note[0]
            members = {'n1': ['a', 'b'], 'n2': ['b', 'c']}[key]
            for row in report['counters']:
                for witness in (row['minimum_witness'], row['maximum_witness']):
                    self.assertEqual(sum(witness[member] for member in members), note[1])
        self.assertTrue(report['feasible'])
        self.assertEqual(report['range']['minimum_received'] <= report['range']['maximum_received'],
                         True)

    def test_tiers_answer_each_restamp_budget_and_keep_a_settlement(self):
        report = self.call('plan', self.batch([
            {'id': 'n1', 'counters': ['a', 'b', 'c'], 'received': 4}]))
        budgets = [row['max_restamps'] for row in report['tiers']]
        self.assertEqual(budgets, [0, 1, 2, 3])
        self.assertFalse(report['tiers'][0]['feasible'])
        self.assertEqual(report['tiers'][1]['max_change'], 4)
        self.assertEqual(report['tiers'][2]['max_change'], 2)

    def test_worked_example_signs_the_smallest_largest_change(self):
        report = self.call('sign', self.batch(
            [{'id': 'n1', 'counters': ['a', 'b', 'c'], 'received': 4}],
            slip='s1', limits={'max_restamps': 1, 'max_change': 2}, at=1))
        self.assertEqual(report['settlement'], 'service_decision')
        self.assertEqual((report['restamps'], report['max_change']), (2, 2))
        self.assertEqual(report['received'], 4)
        self.assertEqual(report['percent'], 33.333)

    def test_limits_that_hold_are_followed(self):
        report = self.call('sign', self.batch(
            [{'id': 'n1', 'counters': ['a', 'b', 'c'], 'received': 4}],
            slip='s1', limits={'max_restamps': 2, 'max_change': 2}, at=1))
        self.assertEqual(report['settlement'], 'within_limits')

    def test_signed_settlement_is_never_dominated(self):
        for restamps in range(4):
            for change in range(5):
                report = self.call('sign', self.batch(
                    [{'id': 'n1', 'counters': ['a', 'b', 'c'], 'received': 4}],
                    slip=f's-{restamps}-{change}',
                    limits={'max_restamps': restamps, 'max_change': change}, at=1))
                for tier in report['tiers']:
                    if not tier['feasible']:
                        continue
                    no_worse = (tier['restamps'] <= report['restamps']
                                and tier['max_change'] <= report['max_change'])
                    better = (tier['restamps'] < report['restamps']
                              or tier['max_change'] < report['max_change'])
                    self.assertFalse(no_worse and better)

    def test_conflicting_notes_name_an_irreducible_group(self):
        report = self.call('plan', self.batch([
            {'id': 'x', 'counters': ['a'], 'received': 3},
            {'id': 'y', 'counters': ['a'], 'received': 1}]))
        self.assertFalse(report['feasible'])
        self.assertEqual(report['status'], 'rejected')
        self.assertEqual(sorted(report['conflict']['notes']), ['x', 'y'])
        # Dropping either one leaves a consistent group.
        for keep in ('x', 'y'):
            only = [note for note in report['conflict']['notes'] if note == keep]
            data = self.batch([note for note in [
                {'id': 'x', 'counters': ['a'], 'received': 3},
                {'id': 'y', 'counters': ['a'], 'received': 1}] if note['id'] in only])
            self.assertTrue(self.call('plan', data)['feasible'])

    def test_sign_refuses_irreconcilable_notes(self):
        with self.assertRaises(ServiceError) as raised:
            self.call('sign', self.batch(
                [{'id': 'x', 'counters': ['a'], 'received': 3},
                 {'id': 'y', 'counters': ['a'], 'received': 1}], slip='s1', at=1))
        self.assertEqual(raised.exception.code, 'note_conflict')


class StampTests(SettlementSetup, unittest.TestCase):
    def setUp(self):
        self.start()
        self.notes = [{'id': 'n1', 'counters': ['a', 'b'], 'received': 2},
                      {'id': 'n2', 'counters': ['b', 'c'], 'received': 1}]
        self.call('sign', {**self.batch(self.notes), 'slip': 's1', 'batch': 'batch-1', 'at': 1})

    def test_stamp_is_fixed_and_retry_does_not_double_count(self):
        first = self.call('stamp', {'slip': 's1', 'counter': 'a', 'received': 2, 'at': 2})
        self.assertTrue(first['recorded'])
        retry = self.call('stamp', {'slip': 's1', 'counter': 'a', 'received': 2, 'at': 3})
        self.assertFalse(retry['recorded'])
        self.assertEqual(retry['received'], 2)
        with self.assertRaises(ServiceError) as raised:
            self.call('stamp', {'slip': 's1', 'counter': 'a', 'received': 3, 'at': 4})
        self.assertEqual(raised.exception.code, 'stamp_conflict')

    def test_reissue_keeps_stamps_and_plans_the_rest(self):
        self.call('stamp', {'slip': 's1', 'counter': 'a', 'received': 2, 'at': 2})
        notes = [{'id': 'n1', 'counters': ['a', 'b'], 'received': 3},
                 {'id': 'n2', 'counters': ['b', 'c'], 'received': 1}]
        report = self.call('sign', {**self.batch(notes), 'slip': 's2', 'batch': 'batch-1', 'at': 3})
        values = {row['counter']: (row['received'], row['stamped']) for row in report['assignment']}
        self.assertEqual(values['a'], (2, True))
        self.assertEqual((values['b'][0], values['c'][0]), (1, 0))

    def test_conflicting_stamp_suspends_the_remaining_counters(self):
        self.call('stamp', {'slip': 's1', 'counter': 'a', 'received': 2, 'at': 2})
        report = self.call('sign', {
            **self.batch([{'id': 'n1', 'counters': ['a', 'b'], 'received': 1}]),
            'slip': 's2', 'batch': 'batch-1', 'at': 3})
        self.assertFalse(report['feasible'])
        self.assertEqual(report['status'], 'suspended')
        self.assertEqual(report['suspended'], ['b', 'c'])
        self.assertEqual(report['conflict']['notes'], ['n1'])
        self.assertEqual(report['conflict']['stamps'], [{'counter': 'a', 'received': 2}])

    def test_read_back_keeps_signed_values_and_actual_stamps(self):
        self.call('stamp', {'slip': 's1', 'counter': 'a', 'received': 2, 'at': 2})
        back = self.call('read', {'slip': 's1'})
        self.assertEqual(back['stamped'], ['a'])
        self.assertEqual(back['stamps'][0]['received'], 2)
        # The signed slip keeps the range it was signed with ...
        self.assertEqual(back['range']['minimum_received'], 2)
        self.assertEqual(back['range']['maximum_received'], 3)
        # ... while the live view follows the stamp.
        self.assertEqual(back['live']['range']['minimum_received'], 3)
        self.assertEqual(back['live']['range']['maximum_received'], 3)
        self.assertEqual(len(back['assignment']), 3)
        self.assertEqual({row['counter'] for row in back['assignment']}, {'a', 'b', 'c'})


class ConcurrencyAndSpeedTests(SettlementSetup, unittest.TestCase):
    def setUp(self):
        self.start(quotes=(3, 3), signed=(0, 0), keys=('a', 'b'))

    def test_repeated_reads_are_stable_and_fast(self):
        self.call('sign', self.batch([], slip='s1', at=1))
        timings = []
        seen = set()
        for _ in range(20):
            start = time.perf_counter()
            back = self.call('read', {'slip': 's1'})
            timings.append((time.perf_counter() - start) * 1000)
            seen.add((back['range']['minimum_percent'], back['range']['maximum_percent']))
        timings.sort()
        self.assertEqual(len(seen), 1)
        self.assertLessEqual(timings[18], 80.0)

    def test_stamp_and_resign_race_keeps_one_outcome(self):
        def stamp_job(_):
            try:
                return self.app.dispatch('stamp-intake-settlement',
                                         {'slip': 's1', 'counter': 'a', 'received': 1, 'at': 4},
                                         'stamp-key')
            except ServiceError:
                return None

        def sign_job(_):
            try:
                return self.app.dispatch('sign-intake-settlement', {
                    **self.batch([{'id': 'n1', 'counters': ['a', 'b'], 'received': 2}]),
                    'slip': 's2', 'batch': 'batch-1', 'at': 4}, 'sign-key')
            except ServiceError:
                return None

        self.call('sign', {**self.batch([]), 'slip': 's1', 'batch': 'batch-1', 'at': 1})
        with ThreadPoolExecutor(max_workers=6) as pool:
            jobs = [pool.submit(stamp_job, index) for index in range(6)]
            jobs += [pool.submit(sign_job, index) for index in range(6)]
            for job in jobs:
                job.result()
        back = self.call('read', {'slip': 's1'})
        self.assertEqual(len(back['stamps']), 1)
        self.assertEqual(back['stamps'][0]['received'], 1)


if __name__ == '__main__':
    unittest.main()
