from datetime import timedelta
from types import SimpleNamespace

import pytest

from bakeryrelay.batch_allocation import planner
from bakeryrelay.batch_allocation.contracts import BatchTicket, GroupError
from bakeryrelay.batch_allocation.service import group_allocate, is_stale, reallocate, stale_against
from bakeryrelay.flow import run_group
from bakeryrelay.handover_clearance.contracts import DonationDecision, Eligibility
from bakeryrelay.receiver_register.service import snapshot
from bakeryrelay.settings import case_records, source_records
from bakeryrelay.surplus_descriptor.service import parse


def group():
    cases = {case['key']: case for case in case_records()}
    return [cases['primary'], cases['secondary']]


def manual_ticket(key, boxes, units, admitted, capacities):
    decisions = tuple(
        DonationDecision(station, station, 1, 'g', (), 0.0, {'max_units': capacities[station]},
                         {'handoff_minute': 0})
        for station in admitted)
    order = parse({'text': key, 'as_of': '2026-11-29T11:00:00+08:00', 'top_k': 5,
                   'criteria': {'goods': ['餐包'], 'allergens': [], 'ready': 860, 'expiry': 1200,
                                'boxes': boxes, 'units': units}})
    return BatchTicket(key, key, order, Eligibility(decisions, ()))


def brute(tickets, priority):
    order = sorted(tickets, key=lambda ticket: (len(ticket.admitted_ids), -ticket.boxes, ticket.key))
    capacities = {d.key: d.business_row['max_units'] for t in tickets for d in t.decisions.admitted}
    best = [None]

    def walk_ticket(index, caps, covered, servings):
        if index == len(order):
            pair = (covered, servings) if priority == planner.COVERAGE_FIRST else (servings, covered)
            if best[0] is None or pair > best[0]:
                best[0] = pair
            return
        ticket = order[index]

        def combinations(slot, left, chosen):
            if slot == len(ticket.admitted_ids):
                yield chosen[:]
                return
            station = ticket.admitted_ids[slot]
            ceiling = min(left, caps[station] // ticket.units)
            for count in range(ceiling, -1, -1):
                chosen.append((station, count))
                yield from combinations(slot + 1, left - count, chosen)
                chosen.pop()

        for chosen in combinations(0, ticket.boxes, []):
            remaining = dict(caps)
            boxes = 0
            for station, count in chosen:
                remaining[station] -= count * ticket.units
                boxes += count
            walk_ticket(index + 1, remaining, covered + (1 if boxes else 0), servings + boxes * ticket.units)

    walk_ticket(0, capacities, 0, 0)
    return best[0]


def test_same_moment_required():
    cases = {case['key']: case for case in case_records()}
    later = {**cases['secondary'], 'request': {**cases['secondary']['request']}}
    later['request']['as_of'] = '2026-11-29T12:00:00+08:00'
    with pytest.raises(GroupError, match='时点相同'):
        group_allocate([cases['primary'], later])


def test_empty_group_rejected():
    with pytest.raises(GroupError, match='1 至'):
        group_allocate([])


def test_duplicate_batch_key_rejected():
    docs = group()
    with pytest.raises(GroupError, match='编号冲突'):
        group_allocate([docs[0], docs[0]])


def test_whole_boxes_only_and_within_inventory():
    allocation = group_allocate(group())
    tally = {}
    for shipment in allocation.recommended.shipments:
        assert shipment.boxes >= 1
        assert shipment.servings == shipment.boxes * shipment.units
        tally[shipment.batch] = tally.get(shipment.batch, 0) + shipment.boxes
    limits = {ticket.key: ticket.boxes for ticket in allocation.tickets}
    assert all(tally[key] <= limits[key] for key in tally)


def test_shared_capacity_never_exceeded():
    allocation = group_allocate(group())
    capacities = {station.key: station.capacity for station in allocation.stations}
    used = {}
    for shipment in allocation.recommended.shipments:
        used[shipment.station] = used.get(shipment.station, 0) + shipment.servings
    assert all(used[station] <= capacities[station] for station in used)


def test_shipments_target_admitted_stations_only():
    allocation = group_allocate(group())
    admitted = {ticket.key: set(ticket.admitted_ids) for ticket in allocation.tickets}
    for shipment in allocation.recommended.shipments:
        assert shipment.station in admitted[shipment.batch]


def test_input_order_does_not_change_group_plan():
    docs = group()
    forward = group_allocate(docs)
    backward = group_allocate(docs[::-1])
    assert forward.recommended == backward.recommended
    assert forward.allocation_id == backward.allocation_id


def test_repeat_same_group_same_receipt():
    docs = group()
    assert group_allocate(docs).as_receipt() == group_allocate(docs).as_receipt()


def test_catalog_update_invalidates_allocation():
    docs = group()
    allocation = group_allocate(docs)
    later = snapshot(source_records(), allocation.as_of + timedelta(hours=6))
    assert stale_against(allocation, later) is True
    current = snapshot(source_records(), allocation.as_of)
    assert stale_against(allocation, current) is False
    assert is_stale(allocation) is False


def test_recompute_after_update_uses_new_snapshot():
    docs = group()
    allocation = group_allocate(docs)
    refreshed = reallocate(docs, source_records())
    assert refreshed.stamp == allocation.stamp


def test_catalog_update_forces_full_regroup():
    # D-11 的午后修订在 13:00+08 才发布；把整组切到该时点后快照指纹变化，旧分配失效。
    docs = group()
    early = group_allocate(docs)
    matured = []
    for document in docs:
        request = {**document['request'], 'as_of': '2026-11-29T14:00:00+08:00'}
        matured.append({**document, 'request': request})
    later = reallocate(matured, source_records())
    assert later.stamp != early.stamp
    assert stale_against(early, snapshot(source_records(), later.as_of)) is True
    assert later.allocation_id != early.allocation_id


def test_policy_tradeoff_is_exposed():
    # 直接构造站点余量，让“先装大箱”与“保全部批单”产生分歧。
    caps = {'D-32': 74, 'D-41': 38}
    tickets = (
        manual_ticket('bulk', 14, 8, ('D-32', 'D-41'), caps),
        manual_ticket('small', 1, 4, ('D-32',), caps),
    )
    coverage, frontier = planner.solve_group(tickets, planner.COVERAGE_FIRST)
    widest, _ = planner.solve_group(tickets, planner.SERVINGS_FIRST)
    assert len(coverage.covered) == 2
    assert len(widest.covered) == 1
    assert widest.servings > coverage.servings
    assert {plan.plan_id for plan in frontier} == {coverage.plan_id, widest.plan_id}


def test_exact_solver_matches_bruteforce():
    import random
    rng = random.Random(17)
    for _ in range(200):
        stations = ['A', 'B', 'C'][:rng.randint(1, 3)]
        caps = {station: rng.choice([4, 8, 12, 16, 24]) for station in stations}
        tickets = []
        for index in range(rng.randint(1, 3)):
            units = rng.choice([2, 4])
            boxes = rng.randint(1, 5)
            admitted = tuple(s for s in stations if rng.random() < 0.6) or (rng.choice(stations),)
            tickets.append(manual_ticket(f'b{index}', boxes, units, admitted, caps))
        tickets = tuple(tickets)
        for priority in (planner.COVERAGE_FIRST, planner.SERVINGS_FIRST):
            chosen = planner._allocate(tickets, priority)
            lookup = {ticket.key: ticket for ticket in tickets}
            covered = len({batch for batch, _, _ in chosen})
            servings = sum(count * lookup[batch].units for batch, _, count in chosen)
            pair = (covered, servings) if priority == planner.COVERAGE_FIRST else (servings, covered)
            assert pair == brute(tickets, priority)


def test_large_group_stays_bounded():
    cases = {case['key']: case for case in case_records()}
    base = cases['primary']
    documents = []
    for index in range(40):
        request = {**base['request'], 'criteria': {**base['request']['criteria'], 'boxes': 3000, 'units': 96}}
        documents.append({'key': f'bulk-{index}', 'label': f'大箱-{index}', 'request': request})
    allocation = group_allocate(documents)
    assert allocation.as_receipt()['totals']['batch_count'] == 40


def test_empty_admission_is_not_covered():
    tickets = (manual_ticket('blocked', 3, 4, (), {}),)
    plan, _ = planner.solve_group(tickets)
    assert plan.shipments == ()
    assert plan.covered == frozenset()


def test_flow_entry_matches_service():
    docs = group()
    assert run_group(docs).as_receipt() == group_allocate(docs).as_receipt()


def test_group_error_is_value_error():
    assert issubclass(GroupError, ValueError)
    with pytest.raises(ValueError):
        group_allocate({'batches': []})
