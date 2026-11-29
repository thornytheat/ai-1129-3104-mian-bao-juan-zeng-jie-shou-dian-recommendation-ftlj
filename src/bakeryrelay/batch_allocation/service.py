from hashlib import sha256
import json

from ..receiver_register.service import snapshot
from ..catchment_recall.service import retrieve
from ..handover_clearance.service import assess
from ..surplus_descriptor.service import parse
from ..settings import source_records
from .contracts import BatchTicket, GroupAllocation, GroupError, StationSlot
from .planner import COVERAGE_FIRST, SERVINGS_FIRST, solve_group, verify_plan

MAX_BATCHES = 40
POLICIES = (COVERAGE_FIRST, SERVINGS_FIRST)


def _stations(tickets, view):
    wanted = {decision.key for ticket in tickets for decision in ticket.decisions.admitted}
    return tuple(StationSlot(entry.key, entry.title, entry.group, entry.facts['max_units'])
                 for entry in view.rows if entry.key in wanted)


def _fingerprint(as_of, stamp, policy, tickets, plan):
    payload = {'as_of': as_of.isoformat(), 'stamp': stamp, 'policy': policy,
               'batches': sorted([[ticket.key, ticket.label, ticket.order.surplus_lot, ticket.admitted_ids]
                                  for ticket in tickets]),
               'plan': sorted([shipment.batch, shipment.station, shipment.boxes] for shipment in plan.shipments)}
    raw = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    return sha256(raw).hexdigest()


def _tickets(documents, orders, view):
    tickets = []
    keys = set()
    for index, (document, order) in enumerate(zip(documents, orders), 1):
        key = document.get('key') or f'batch-{index}'
        if key in keys:
            raise GroupError('批单编号冲突 ' + key)
        keys.add(key)
        decisions = assess(order, view, retrieve(order, view))
        tickets.append(BatchTicket(key, document.get('label') or key, order, decisions))
    return tuple(tickets)


def group_allocate(documents, history=None, policy=None, node_budget=None):
    if isinstance(documents, dict):
        policy = policy or documents.get('policy', COVERAGE_FIRST)
        documents = documents.get('batches')
    if not isinstance(documents, (list, tuple)) or not documents or len(documents) > MAX_BATCHES:
        raise GroupError(f'整组分配需要 1 至 {MAX_BATCHES} 张批单')
    policy = policy or COVERAGE_FIRST
    if policy not in POLICIES:
        raise GroupError('未知整组分配策略 ' + str(policy))
    if not all(isinstance(document, dict) for document in documents):
        raise GroupError('每张批单应为对象')
    events = source_records() if history is None else history
    orders = [parse(document.get('request', document)) for document in documents]
    moments = {order.as_of for order in orders}
    if len(moments) != 1:
        raise GroupError('整组分配要求所有批单取货时点相同')
    as_of = next(iter(moments))
    view = snapshot(events, as_of)
    tickets = _tickets(documents, orders, view)
    recommended, frontier = solve_group(tickets, policy, node_budget)
    verify_plan(recommended, tickets)
    for plan in frontier:
        verify_plan(plan, tickets)
    fingerprint = _fingerprint(as_of, view.stamp, policy, tickets, recommended)
    return GroupAllocation(as_of, view.stamp, policy, tickets, _stations(tickets, view),
                           recommended, frontier, fingerprint)


def allocation_receipt(allocation):
    return allocation.as_receipt()


def stale_against(allocation, view):
    """上游名录刷新后，快照指纹变化即视为旧分配失效。"""
    return allocation.stamp != view.stamp


def is_stale(allocation, history=None):
    events = source_records() if history is None else history
    view = snapshot(events, allocation.as_of)
    return stale_against(allocation, view)


def reallocate(documents, history=None, policy=None, node_budget=None):
    """整组重算；调用方在名录更新后直接以新快照重新求解。"""
    return group_allocate(documents, history, policy, node_budget)
