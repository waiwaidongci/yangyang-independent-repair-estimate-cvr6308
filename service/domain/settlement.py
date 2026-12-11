"""Settle intake quotes against signed counts and workshop delivery notes.

Each counter (candidate) in a batch issued a fixed number of settled quotes;
every quote yields at most one watch.  Every counter's clerk signs how many
watches that counter received, and the workshop hands in delivery notes: each
note names a group of counters and the watches that group took together.  Notes
may overlap and several notes may name the same counter; the same batch of
watches is meant on every note.  A settlement is a whole-watch count per counter
that meets every note and stays inside the counter's quote count.

The service answers, for every counter, the lowest and highest count that can
still be part of such a settlement, with a full settlement as witness for each
end, and the tightest three-decimal percentage range over the batch total (the
lower end floors, the upper end ceils, so the range covers every possible intake
ratio and moving either end one step inward would lose one).  Equal scaling of
quotes and watches leaves the range unchanged.

It also answers, for every number of counters allowed to re-stamp, the smallest
possible largest change from the signed counts with a settlement to back it, and
signs one settlement: inside both sides' limits when they can be met, otherwise
by the service's own decision, which is never dominated by a settlement that
costs one side less and the other no more.

Stamps record a counter's actual intake against a signed slip.  A stamped count
is fixed from then on; a re-issued slip keeps it and plans the remaining counters
against the newer notes.  If even the stamped counts cannot meet the notes the
remaining counters are suspended and the conflicting stamps and notes are handed
back for review.  A note set that cannot be reconciled on its own is refused.
"""
from itertools import product
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from .editions import identifier, integer
from .strategy import ratio_range

MAX_COUNTERS = 8
MAX_QUOTES = 10
MAX_NOTES = 12
_MISSING = object()


# --------------------------------------------------------------------------- #
# Input normalisation
# --------------------------------------------------------------------------- #

def _first(record, names, label, default=_MISSING):
    for name in names:
        if name in record:
            return record[name]
    if default is not _MISSING:
        return default
    raise ValueError(f'{label} is required')


def _count(record, names, label, minimum, maximum, default=_MISSING):
    return integer(_first(record, names, label, default), label, minimum, maximum)


def _optional_count(record, names, label, minimum, maximum):
    value = _first(record, names, label, default=None)
    if value is None:
        return None
    return integer(value, label, minimum, maximum)


def _counters(data):
    raw = _first(data, ('counters', 'shops', 'stations'), 'counters')
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_COUNTERS:
        raise ValueError(f'counters must contain 1–{MAX_COUNTERS} counter objects')
    counters, seen = [], set()
    for entry in raw:
        if not isinstance(entry, dict):
            raise ValueError('Each counter must be an object')
        key = identifier(_first(entry, ('key', 'counter', 'shop'), 'key'), 'counter')
        if key in seen:
            raise ValueError('counter key is duplicated')
        seen.add(key)
        quotes = _count(entry, ('quotes', 'total', 'sent', 'settled', 'estimates'),
                        'quotes', 1, MAX_QUOTES)
        signed = _optional_count(entry, ('signed', 'received', 'count', 'declared', 'claimed'),
                                 'signed', 0, quotes)
        counters.append({'key': key, 'quotes': quotes, 'signed': signed})
    return counters


def _notes(data, keys):
    raw = _first(data, ('notes', 'delivery_notes', 'tallies', 'receipts'), 'notes', default=[])
    if raw is None:
        return []
    if not isinstance(raw, list) or len(raw) > MAX_NOTES:
        raise ValueError(f'notes must contain at most {MAX_NOTES} note objects')
    index = {key: position for position, key in enumerate(keys)}
    notes, seen = [], set()
    for position, entry in enumerate(raw, 1):
        if not isinstance(entry, dict):
            raise ValueError('Each note must be an object')
        name = identifier(_first(entry, ('id', 'note', 'number', 'slip'),
                                 'id', default=f'n{position}'), 'note')
        if name in seen:
            raise ValueError('note identifier is duplicated')
        seen.add(name)
        group = _first(entry, ('counters', 'shops', 'keys', 'group'), 'counters')
        if not isinstance(group, list) or not group:
            raise ValueError('Each note must name at least one counter')
        names = [identifier(value, 'counter') for value in group]
        if len(names) != len(set(names)):
            raise ValueError('A note names a counter twice')
        if any(name_ not in index for name_ in names):
            raise ValueError(f'A note names an unknown counter: {names[0]}')
        count = _count(entry, ('received', 'count', 'watches', 'amount', 'total'),
                       'received', 0, 10_000)
        notes.append({'id': name, 'index': tuple(sorted(index[name_] for name_ in names)),
                      'count': count})
    return notes


def _limits(data, counters):
    raw = data.get('limits')
    if raw is None and ('max_restamps' in data or 'max_change' in data):
        raw = {'max_restamps': data.get('max_restamps'),
               'max_change': data.get('max_change')}
        raw = {key: value for key, value in raw.items() if value is not None}
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise ValueError('limits must be an object')
    restamps = integer(_first(raw, ('max_restamps', 'max_moves', 'max_stamps', 'restamps'),
                              'max_restamps', default=len(counters)),
                       'max_restamps', 0, len(counters))
    change = _first(raw, ('max_change', 'max_delta', 'change', 'max_changes'),
                    'max_change', default=MAX_QUOTES)
    if isinstance(change, bool) or not isinstance(change, (int, float)) or not 0 <= change <= MAX_QUOTES:
        raise ValueError(f'max_change must be a number between 0 and {MAX_QUOTES}')
    return {'max_restamps': restamps, 'max_change': change}


# --------------------------------------------------------------------------- #
# Exhaustive but split analysis of one batch
# --------------------------------------------------------------------------- #

class Analysis:
    """Whole-watch settlements for one batch under optional fixed stamps."""

    def __init__(self, counters, notes, fixed=None):
        self.counters = counters
        self.notes = notes
        self.fixed = dict(fixed or {})
        self.keys = [counter['key'] for counter in counters]
        self.index = {key: position for position, key in enumerate(self.keys)}
        self.quotas = [counter['quotes'] for counter in counters]
        self.signed = [counter['signed'] for counter in counters]
        self.domains = [tuple([self.fixed[position]]) if position in self.fixed
                        else tuple(range(self.quotas[position] + 1))
                        for position in range(len(counters))]
        self.target = tuple(note['count'] for note in notes)
        self.half = len(counters) // 2
        self.left_indices = list(range(self.half))
        self.right_indices = list(range(self.half, len(counters)))
        self.change_indices = [position for position in range(len(counters))
                               if position not in self.fixed]
        self.fixed_change = max((abs(self.fixed[position] - self.signed[position])
                                 for position in self.fixed), default=0)
        self.left_states = self._states(self.left_indices)
        self.right_states = self._states(self.right_indices)
        self.left_by_signature = self._group(self.left_states, self.left_indices, low=True)
        self.right_by_signature = self._group(self.right_states, self.right_indices, low=False)

    def _states(self, indices):
        local = {index: position for position, index in enumerate(indices)}
        note_positions = [tuple(local[index] for index in note['index'] if index in local)
                          for note in self.notes]
        states = []
        for combo in product(*[self.domains[index] for index in indices]):
            signature = tuple(sum(combo[position] for position in positions)
                              for positions in note_positions)
            states.append((combo, signature))
        return states

    def _group(self, states, indices, low):
        grouped = {}
        for combo, signature in states:
            row = grouped.get(signature)
            if row is None:
                grouped[signature] = {
                    'min_total': sum(combo), 'max_total': sum(combo),
                    'low': combo, 'high': combo,
                    'values': {position: (value, combo, value, combo)
                               for position, value in zip(indices, combo)}}
                continue
            total = sum(combo)
            if total < row['min_total']:
                row['min_total'], row['low'] = total, combo
            if total > row['max_total']:
                row['max_total'], row['high'] = total, combo
            for position, value in zip(indices, combo):
                lowest, _, highest, _ = row['values'][position]
                if value < lowest:
                    row['values'][position] = (value, combo, highest, row['values'][position][3])
                elif value > highest:
                    row['values'][position] = (lowest, row['values'][position][1], value, combo)
        return grouped

    @staticmethod
    def _need(target, signature):
        return tuple(want - got for want, got in zip(target, signature))

    def feasible(self):
        return any(self._need(self.target, signature) in self.left_by_signature
                   for _, signature in self.right_states)

    def totals(self):
        best_low = best_high = None
        pair_low = pair_high = None
        for combo, signature in self.right_states:
            row = self.left_by_signature.get(self._need(self.target, signature))
            if row is None:
                continue
            right_total = sum(combo)
            if best_low is None or row['min_total'] + right_total < best_low:
                best_low, pair_low = row['min_total'] + right_total, (row['low'], combo)
            if best_high is None or row['max_total'] + right_total > best_high:
                best_high, pair_high = row['max_total'] + right_total, (row['high'], combo)
        return best_low, best_high, pair_low, pair_high

    def _whole(self, left, right):
        return dict(zip(self.keys, left + right))

    def bounds(self):
        rows = [None] * len(self.counters)
        for combo, signature in self.right_states:
            row = self.left_by_signature.get(self._need(self.target, signature))
            if row is None:
                continue
            for position in self.left_indices:
                low_value, low_combo, high_value, high_combo = row['values'][position]
                current = rows[position]
                if current is None or low_value < current['minimum']:
                    _keep(rows, position, low_value, self._whole(low_combo, combo), 'low')
                if current is None or high_value > current['maximum']:
                    _keep(rows, position, high_value, self._whole(high_combo, combo), 'high')
            for offset in range(len(self.right_indices)):
                position = self.right_indices[offset]
                value = combo[offset]
                current = rows[position]
                if current is None or value < current['minimum']:
                    _keep(rows, position, value, self._whole(row['low'], combo), 'low')
                if current is None or value > current['maximum']:
                    _keep(rows, position, value, self._whole(row['high'], combo), 'high')
        for combo, signature in self.left_states:
            row = self.right_by_signature.get(self._need(self.target, signature))
            if row is None:
                continue
            for position in self.right_indices:
                low_value, low_combo, high_value, high_combo = row['values'][position]
                current = rows[position]
                if current is None or low_value < current['minimum']:
                    _keep(rows, position, low_value, self._whole(combo, low_combo), 'low')
                if current is None or high_value > current['maximum']:
                    _keep(rows, position, high_value, self._whole(combo, high_combo), 'high')
        return rows

    def min_changed(self, cap):
        """Fewest changed un-stamped counters, with every change at most ``cap``."""
        position_in_left = {position: offset for offset, position in enumerate(self.left_indices)}
        allowed = {}
        for combo, signature in self.left_states:
            if any(abs(combo[offset] - self.signed[position]) > cap
                   for position, offset in position_in_left.items()
                   if position in self.change_indices):
                continue
            changed = sum(1 for position, offset in position_in_left.items()
                          if position in self.change_indices
                          and combo[offset] != self.signed[position])
            best = allowed.get(signature)
            if best is None or changed < best[0]:
                allowed[signature] = (changed, combo)
        if not allowed:
            return None
        position_in_right = {position: offset for offset, position in enumerate(self.right_indices)}
        best = None
        for combo, signature in self.right_states:
            if any(abs(combo[offset] - self.signed[position]) > cap
                   for position, offset in position_in_right.items()
                   if position in self.change_indices):
                continue
            left = allowed.get(self._need(self.target, signature))
            if left is None:
                continue
            changed = left[0] + sum(1 for position, offset in position_in_right.items()
                                    if position in self.change_indices
                                    and combo[offset] != self.signed[position])
            if best is None or changed < best[0]:
                best = (changed, left[1] + combo)
        return best

    def tiers(self):
        if not self.feasible():
            return []
        at_cap = {}
        for cap in range(MAX_QUOTES + 1):
            found = self.min_changed(cap)
            if found is not None:
                at_cap[cap] = found
        rows, previous = [], None
        for budget in range(len(self.counters) + 1):
            cap = next((candidate for candidate in sorted(at_cap)
                        if at_cap[candidate][0] <= budget), None)
            if cap is None:
                rows.append({'max_restamps': budget, 'max_moves': budget, 'feasible': False,
                             'restamps': None, 'max_change': None, 'assignment': []})
                previous = None
                continue
            if previous is not None and previous['max_change'] == max(cap, self.fixed_change):
                rows.append({**previous, 'max_restamps': budget, 'max_moves': budget})
                continue
            changed, values = at_cap[cap]
            row = {'max_restamps': budget, 'max_moves': budget, 'feasible': True,
                   'restamps': changed, 'max_change': max(cap, self.fixed_change),
                   'assignment': self.assignment(values)}
            rows.append(row)
            previous = row
        return rows

    def assignment(self, values):
        rows = []
        for position, key in enumerate(self.keys):
            value, signed = values[position], self.signed[position]
            rows.append({'counter': key, 'key': key, 'received': value, 'signed': signed,
                         'change': value - signed,
                         'restamped': position in self.change_indices and value != signed,
                         'stamped': position in self.fixed})
        return rows


def _keep(rows, position, value, whole, side):
    row = rows[position]
    if row is None:
        rows[position] = {'minimum' if side == 'low' else 'maximum': value,
                          'minimum_witness' if side == 'low' else 'maximum_witness': whole}
        return
    name = 'minimum' if side == 'low' else 'maximum'
    current = row.get(name)
    if current is None or (value < current if side == 'low' else value > current):
        row[name] = value
        row['minimum_witness' if side == 'low' else 'maximum_witness'] = whole


# --------------------------------------------------------------------------- #
# Report assembly
# --------------------------------------------------------------------------- #

def _report(counters, notes, fixed, limits):
    analysis = Analysis(counters, notes, fixed)
    if not analysis.feasible():
        return _suspended(counters, notes, fixed)
    low, high, pair_low, pair_high = analysis.totals()
    quotes = sum(counter['quotes'] for counter in counters)
    view = ratio_range(low, quotes, 0, low=low, high=high)
    view.update({'minimum_received': low, 'maximum_received': high, 'quotes': quotes,
                 'minimum_witness': analysis._whole(*pair_low),
                 'maximum_witness': analysis._whole(*pair_high)})
    tiers = analysis.tiers()
    chosen = _choose(tiers, limits)
    counters_view = []
    for counter, row in zip(counters, analysis.bounds()):
        counters_view.append({'counter': counter['key'], 'key': counter['key'],
                              'quotes': counter['quotes'], 'signed': counter['signed'],
                              'minimum': row['minimum'], 'maximum': row['maximum'],
                              'minimum_witness': row['minimum_witness'],
                              'maximum_witness': row['maximum_witness'],
                              'stamped': analysis.index[counter['key']] in fixed})
    report = {'feasible': True, 'status': 'signed',
              'reason': None, 'conflict': None, 'conflict_notes': [],
              'counters': counters_view, 'range': view, 'tiers': tiers,
              'settlement': chosen[0], 'restamps': chosen[1], 'max_change': chosen[2],
              'max_moves': chosen[1], 'assignment': chosen[3],
              'stamps': _stamp_view(counters, fixed), 'suspended': []}
    if chosen[0] is not None:
        received = sum(row['received'] for row in chosen[3])
        report['received'] = received
        report['percent'] = percent_point(received, quotes)
    return report


def _suspended(counters, notes, fixed):
    conflict = _minimal_conflict(counters, notes, fixed)
    return {'feasible': False, 'status': 'suspended', 'reason': 'stamp_conflict',
            'conflict': conflict, 'conflict_notes': conflict['notes'],
            'counters': [{'counter': counter['key'], 'key': counter['key'],
                          'quotes': counter['quotes'], 'signed': counter['signed'],
                          'minimum': None, 'maximum': None,
                          'minimum_witness': None, 'maximum_witness': None,
                          'stamped': position in fixed}
                         for position, counter in enumerate(counters)],
            'range': None, 'tiers': [], 'settlement': None, 'restamps': None,
            'max_change': None, 'max_moves': None, 'assignment': [],
            'stamps': _stamp_view(counters, fixed),
            'suspended': [counter['key'] for position, counter in enumerate(counters)
                          if position not in fixed]}


def _live(counters, notes, fixed, limits):
    """Cheap current view: no per-budget tiers, only the feasible settlement."""
    analysis = Analysis(counters, notes, fixed)
    if not analysis.feasible():
        return _suspended(counters, notes, fixed)
    low, high, pair_low, pair_high = analysis.totals()
    quotes = sum(counter['quotes'] for counter in counters)
    view = ratio_range(low, quotes, 0, low=low, high=high)
    view.update({'minimum_received': low, 'maximum_received': high, 'quotes': quotes,
                 'minimum_witness': analysis._whole(*pair_low),
                 'maximum_witness': analysis._whole(*pair_high)})
    found = analysis.min_changed(MAX_QUOTES)
    assignment = analysis.assignment(found[1]) if found is not None else []
    counters_view = []
    for counter, row in zip(counters, analysis.bounds()):
        counters_view.append({'counter': counter['key'], 'key': counter['key'],
                              'quotes': counter['quotes'], 'signed': counter['signed'],
                              'minimum': row['minimum'], 'maximum': row['maximum'],
                              'minimum_witness': row['minimum_witness'],
                              'maximum_witness': row['maximum_witness'],
                              'stamped': analysis.index[counter['key']] in fixed})
    report = {'feasible': True, 'status': 'stamped' if fixed else 'signed',
              'reason': None, 'conflict': None, 'conflict_notes': [],
              'counters': counters_view, 'range': view, 'tiers': [],
              'settlement': ('within_limits' if limits else 'service_decision') if found
              else None,
              'restamps': found[0] if found else 0,
              'max_change': found[0] if found else None,
              'max_moves': found[0] if found else 0,
              'assignment': assignment,
              'stamps': _stamp_view(counters, fixed), 'suspended': []}
    if assignment:
        received = sum(row['received'] for row in assignment)
        report['received'] = received
        report['percent'] = percent_point(received, quotes)
    return report


def _stamp_view(counters, fixed):
    return [{'counter': counters[position]['key'], 'received': value, 'stamped': True}
            for position, value in sorted(fixed.items())]


def _choose(tiers, limits):
    """Pick (kind, restamps, max_change, assignment), never a dominated point.

    ``tiers`` holds, for each re-stamp budget, the smallest largest change and a
    settlement that reaches it.  Points that another budget dominates - no more
    re-stamps and no larger change, with one strictly better - are dropped before
    choosing, so the signed arrangement can never be improved for one side
    without costing the other.
    """
    points = [row for row in tiers if row['feasible']]
    pareto = [row for row in points
              if not any(other is not row
                         and other['restamps'] <= row['restamps']
                         and other['max_change'] <= row['max_change']
                         and (other['restamps'], other['max_change'])
                         != (row['restamps'], row['max_change'])
                         for other in points)]
    if not pareto:
        return None, None, None, []
    if limits is None:
        best = min(pareto, key=lambda row: (row['max_change'], row['restamps']))
        return 'service_decision', best['restamps'], best['max_change'], best['assignment']
    restamps, change = limits['max_restamps'], limits['max_change']
    feasible = [row for row in pareto
                if row['restamps'] <= restamps and row['max_change'] <= change]
    if feasible:
        best = min(feasible, key=lambda row: (row['max_change'], row['restamps']))
        return 'within_limits', best['restamps'], best['max_change'], best['assignment']

    def excess(row):
        over_moves = max(0, row['restamps'] - restamps)
        over_change = max(0, row['max_change'] - change)
        return (max(over_moves, over_change), over_moves + over_change,
                row['max_change'], row['restamps'])
    best = min(pareto, key=excess)
    return 'service_decision', best['restamps'], best['max_change'], best['assignment']


def percent_point(received, quotes):
    """Nearest three-decimal percentage of received over settled quotes."""
    if quotes <= 0:
        return 0.0
    return ((2 * received * 100_000 + quotes) // (2 * quotes)) / 1000


# --------------------------------------------------------------------------- #
# Conflict isolation
# --------------------------------------------------------------------------- #

def _minimal_conflict(counters, notes, fixed):
    """Irreducible set of notes and stamps that cannot hold together.

    Removing any single member of the returned set restores consistency, so the
    workshop gets a group in which every remaining note fits once any one is
    withdrawn.
    """
    items = [('note', position) for position in range(len(notes))]
    items += [('stamp', position) for position in sorted(fixed)]
    keep = list(items)
    for item in items:
        trial = [other for other in keep if other != item]
        if not _items_feasible(counters, notes, fixed, trial):
            keep = trial
    note_ids = [notes[position]['id'] for kind, position in keep if kind == 'note']
    stamp_rows = [{'counter': counters[position]['key'], 'received': fixed[position]}
                  for kind, position in keep if kind == 'stamp']
    return {'notes': note_ids, 'note_ids': note_ids, 'stamps': stamp_rows}


def _items_feasible(counters, notes, fixed, items):
    selected = [notes[position] for kind, position in items if kind == 'note']
    stamps = {position: fixed[position] for kind, position in items if kind == 'stamp'}
    return Analysis(counters, selected, stamps).feasible()


# --------------------------------------------------------------------------- #
# Persistence
# --------------------------------------------------------------------------- #

def configure(db):
    db.execute('''CREATE TABLE IF NOT EXISTS intake_settlement(
        slip TEXT PRIMARY KEY, batch TEXT NOT NULL, seq INTEGER NOT NULL,
        digest TEXT NOT NULL, counters TEXT NOT NULL, notes TEXT NOT NULL,
        limits TEXT, result TEXT NOT NULL, at INTEGER NOT NULL
    )''')
    db.execute('CREATE INDEX IF NOT EXISTS intake_settlement_batch ON intake_settlement(batch, seq)')
    db.execute('''CREATE TABLE IF NOT EXISTS intake_stamp(
        batch TEXT NOT NULL, counter TEXT NOT NULL, received INTEGER NOT NULL,
        slip TEXT NOT NULL, at INTEGER NOT NULL, seq INTEGER NOT NULL,
        PRIMARY KEY(batch, counter)
    )''')


def _batch_key(db, data):
    explicit = _first(data, ('batch', 'batch_id'), 'batch', default=None)
    if explicit is not None:
        return identifier(explicit, 'batch')
    previous = _first(data, ('previous', 'reissue', 'prior', 'after'), 'previous', default=None)
    if previous is not None:
        return _slip_row(db, previous)['batch']
    return None


def _slip_row(db, slip):
    row = db.execute('SELECT * FROM intake_settlement WHERE slip=?', (slip,)).fetchone()
    if row is None:
        raise ServiceError(404, 'unknown_slip', 'Settlement slip does not exist')
    return row


def _latest_slip(db, batch):
    return db.execute('SELECT * FROM intake_settlement WHERE batch=? ORDER BY seq DESC LIMIT 1',
                      (batch,)).fetchone()


def _latest_counters(db, batch):
    row = _latest_slip(db, batch)
    return json.loads(row['counters']) if row is not None else None


def _stamps(db, batch):
    rows = db.execute('SELECT counter, received FROM intake_stamp WHERE batch=? ORDER BY seq',
                      (batch,)).fetchall()
    counters = _latest_counters(db, batch)
    if counters is None:
        return {}
    order = {row['key']: position for position, row in enumerate(counters)}
    return {order[row['counter']]: row['received'] for row in rows if row['counter'] in order}


def _normalise_sign_input(db, data):
    counters = _counters(data)
    batch = _batch_key(db, data)
    previous_counters = _latest_counters(db, batch) if batch is not None else None
    stamps = ({counters[position]['key']: value for position, value in _stamps(db, batch).items()}
              if batch is not None else {})
    if previous_counters is not None:
        if [(row['key'], row['quotes']) for row in previous_counters] != [
                (row['key'], row['quotes']) for row in counters]:
            raise ServiceError(409, 'batch_mismatch',
                               'A batch keeps the same counters and quote counts')
        prior_result = json.loads(_latest_slip(db, batch)['result'])
        signed = {row['counter']: row['received'] for row in prior_result.get('assignment', [])}
        for counter in counters:
            # A stamped count is the counter's real intake from then on.
            if counter['key'] in stamps:
                counter['signed'] = stamps[counter['key']]
            elif counter['signed'] is None:
                counter['signed'] = signed.get(counter['key'], 0)
    else:
        for counter in counters:
            if counter['signed'] is None:
                counter['signed'] = 0
    return counters, batch


# --------------------------------------------------------------------------- #
# Actions
# --------------------------------------------------------------------------- #

def plan(db, data):
    """Read-only bounds, witnesses and per-budget tiers; writes nothing."""
    counters = _counters(data)
    for counter in counters:
        if counter['signed'] is None:
            counter['signed'] = 0
    batch = _batch_key(db, data)
    notes = _notes(data, [counter['key'] for counter in counters])
    limits = _limits(data, counters)
    fixed = _stamps(db, batch) if batch is not None else {}
    if not Analysis(counters, notes, {}).feasible():
        conflict = _minimal_conflict(counters, notes, {})
        return {'feasible': False, 'status': 'rejected', 'reason': 'note_conflict',
                'conflict': conflict, 'conflict_notes': conflict['notes'],
                'batch': batch, 'counters': [], 'range': None, 'tiers': [],
                'settlement': None, 'restamps': None, 'max_change': None,
                'max_moves': None, 'assignment': [], 'stamps': [], 'suspended': [],
                'limits': limits}
    report = _report(counters, notes, fixed, limits)
    report.update({'batch': batch, 'limits': limits, 'status': 'planned', 'slip': None})
    return report


def sign(db, data):
    """Sign one settlement for the batch, honouring stamps and both limits."""
    slip = identifier(data['slip'], 'slip')
    counters, batch = _normalise_sign_input(db, data)
    if batch is None:
        signature = '|'.join(f"{counter['key']}:{counter['quotes']}" for counter in counters)
        batch = 'b-' + payload_hash({'counters': signature})[:12]
    notes = _notes(data, [counter['key'] for counter in counters])
    limits = _limits(data, counters)
    at = integer(data.get('at', 0), 'at')
    digest = payload_hash({'slip': slip, 'counters': counters, 'notes': notes, 'limits': limits})
    known = db.execute('SELECT * FROM intake_settlement WHERE slip=?', (slip,)).fetchone()
    if known is not None:
        if known['digest'] != digest:
            raise ServiceError(409, 'slip_conflict', 'Slip number was signed with different terms')
        return {**json.loads(known['result']), 'reused': True}
    if not Analysis(counters, notes, {}).feasible():
        conflict = _minimal_conflict(counters, notes, {})
        raise ServiceError(409, 'note_conflict',
                           'Delivery notes cannot be reconciled; return to the workshop: '
                           + ', '.join(conflict['notes']))
    fixed = _stamps(db, batch)
    report = _report(counters, notes, fixed, limits)
    report.update({'slip': slip, 'batch': batch, 'at': at, 'limits': limits,
                   'reused': False})
    seq = db.execute('SELECT coalesce(max(seq),0)+1 FROM intake_settlement').fetchone()[0]
    db.execute('INSERT INTO intake_settlement VALUES(?,?,?,?,?,?,?,?,?)',
               (slip, batch, seq, digest, encode(counters), encode(notes),
                encode(limits) if limits is not None else None, encode(report), at))
    return report


def stamp(db, data):
    """Record one counter's actual intake against a signed settlement slip."""
    slip = identifier(_first(data, ('slip', 'settlement', 'ticket'), 'slip'), 'slip')
    counter = identifier(_first(data, ('counter', 'key', 'shop'), 'counter'), 'counter')
    received = integer(_first(data, ('received', 'count', 'watches'), 'received'),
                       'received', 0, MAX_QUOTES)
    at = integer(data.get('at', 0), 'at')
    row = _slip_row(db, slip)
    if _latest_slip(db, row['batch'])['slip'] != slip:
        raise ServiceError(409, 'stale_slip', 'A newer settlement slip replaced this one')
    counters = json.loads(row['counters'])
    index = {item['key']: position for position, item in enumerate(counters)}
    if counter not in index:
        raise ValueError('counter is not part of this settlement')
    if received > counters[index[counter]]['quotes']:
        raise ValueError('received cannot exceed the counter quote count')
    known = db.execute('SELECT received FROM intake_stamp WHERE batch=? AND counter=?',
                       (row['batch'], counter)).fetchone()
    if known is not None:
        if known['received'] != received:
            raise ServiceError(409, 'stamp_conflict', 'The counter already stamped another count')
        return {'slip': slip, 'batch': row['batch'], 'counter': counter, 'received': received,
                'recorded': False, 'reused': True, 'status': 'stamped',
                'suspended': [], 'conflict': None, 'stamps': _stamp_view(
                    json.loads(row['counters']), _stamps(db, row['batch']))}
    seq = db.execute('SELECT coalesce(max(seq),0)+1 FROM intake_stamp').fetchone()[0]
    db.execute('INSERT INTO intake_stamp VALUES(?,?,?,?,?,?)',
               (row['batch'], counter, received, slip, at, seq))
    notes = json.loads(row['notes'])
    limits = json.loads(row['limits']) if row['limits'] else None
    report = _live(counters, notes, _stamps(db, row['batch']), limits)
    return {'slip': slip, 'batch': row['batch'], 'counter': counter, 'received': received,
            'recorded': True, 'reused': False, 'status': 'suspended' if not report['feasible']
            else 'stamped', 'suspended': report['suspended'],
            'conflict': report['conflict'], 'stamps': report['stamps'],
            'assignment': report['assignment'], 'range': report['range']}


def read(db, data):
    """Read back the signed range, assignment and the counters actually stamped."""
    slip = identifier(_first(data, ('slip', 'settlement', 'ticket'), 'slip'), 'slip')
    row = _slip_row(db, slip)
    stored = json.loads(row['result'])
    counters = json.loads(row['counters'])
    notes = json.loads(row['notes'])
    limits = json.loads(row['limits']) if row['limits'] else None
    stamp_rows = [dict(item) for item in db.execute(
        'SELECT counter, received, slip, at, seq FROM intake_stamp WHERE batch=? ORDER BY seq',
        (row['batch'],))]
    fixed = _stamps(db, row['batch'])
    latest = _latest_slip(db, row['batch'])['slip'] == slip
    if fixed or not latest:
        live = _live(counters, notes, fixed, limits)
        live_view = {'status': live['status'], 'assignment': live['assignment'],
                     'range': live['range'], 'suspended': live['suspended'],
                     'conflict': live['conflict']}
        status, suspended, conflict = live['status'], live['suspended'], live['conflict']
    else:
        # Nothing has changed since signing: replay the stored conclusion, so
        # repeated reads stay identical and need no re-analysis.
        live_view = {'status': stored['status'], 'assignment': stored['assignment'],
                     'range': stored['range'], 'suspended': [], 'conflict': None}
        status, suspended, conflict = stored['status'], [], None
    signed = {counter['key']: counter['signed'] for counter in counters}
    return {'slip': row['slip'], 'batch': row['batch'], 'at': row['at'],
            'status': status,
            'settlement': stored['settlement'], 'restamps': stored['restamps'],
            'max_change': stored['max_change'], 'max_moves': stored['restamps'],
            'limits': limits, 'range': stored['range'], 'counters': stored['counters'],
            'tiers': stored['tiers'], 'assignment': stored['assignment'],
            'percent': stored.get('percent'), 'received': stored.get('received'),
            'notes': [{'id': note['id'], 'count': note['count'],
                       'counters': [counters[position]['key'] for position in note['index']]}
                      for note in notes],
            'signed': signed, 'stamps': stamp_rows,
            'stamped': [item['counter'] for item in stamp_rows],
            'live': live_view,
            'suspended': suspended, 'conflict': conflict}
