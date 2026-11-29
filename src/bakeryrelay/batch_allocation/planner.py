"""整组批单的可同时执行分配求解。

同一时点的多张批单共用站点余量：每张批单只能把整箱送往自身通过收货核验的
站点，同一站点收到的总份数不超过其登记容量。求解分两个优先级：

- ``coverage_first``：先保证有去处的批单数最多，再让送出的份数最多；
- ``servings_first``：只追求送出份数最多（作为权衡对照）。

小规模整组（搜索空间可枚举）用记忆化动态规划求精确最优解；规模超过阈值时
用确定性启发式，先保覆盖再尽量装满。两种模式都只在整箱粒度上分配，且结果
对输入顺序不敏感。
"""

from .contracts import GroupPlan, Shipment

COVERAGE_FIRST = 'coverage_first'
SERVINGS_FIRST = 'servings_first'
EXACT_SEARCH_LIMIT = 600_000
DEFAULT_NODE_BUDGET = 600_000


class _BudgetExceeded(Exception):
    pass


def _score(pair, priority, legs):
    covered, servings = pair
    primary = (covered, servings) if priority == COVERAGE_FIRST else (servings, covered)
    return primary + (-legs,)


def _preferred(value, legs, incumbent, incumbent_legs, priority):
    """优先级相同时保留先枚举到的方案，保证对输入顺序不敏感。"""
    if incumbent is None:
        return True
    return _score(value, priority, legs) > _score(incumbent, priority, incumbent_legs)


def _capacities(tickets):
    caps = {}
    for ticket in tickets:
        for decision in ticket.decisions.admitted:
            caps[decision.key] = decision.business_row['max_units']
    return caps


def _order(tickets):
    return sorted(tickets, key=lambda ticket: (len(ticket.admitted_ids), -ticket.boxes, ticket.key))


def _search_size(tickets):
    caps = _capacities(tickets)
    total = 1
    for ticket in tickets:
        per = 1
        for station in ticket.admitted_ids:
            per *= min(ticket.boxes, caps[station] // ticket.units) + 1
        total *= per
        if total > EXACT_SEARCH_LIMIT:
            return total
    return total


def _enumerate(ticket, caps):
    eligible = ticket.admitted_ids
    units = ticket.units

    def walk(slot, left, chosen):
        if slot == len(eligible):
            yield tuple(chosen)
            return
        ceiling = min(left, caps[eligible[slot]] // units)
        for count in range(ceiling, -1, -1):
            chosen.append(count)
            yield from walk(slot + 1, left - count, chosen)
            chosen.pop()

    yield from walk(0, ticket.boxes, [])


def _solve_exact(tickets, priority, node_budget):
    order = _order(tickets)
    caps = _capacities(tickets)
    stations = sorted(caps)
    if not stations:
        return ()
    position = {key: index for index, key in enumerate(stations)}
    start = tuple(caps[key] for key in stations)
    memo = {}
    budget = [node_budget]

    def solve(index, snapshot):
        if index == len(order):
            return (0, 0), ()
        state = (index, snapshot)
        if state in memo:
            return memo[state]
        budget[0] -= 1
        if budget[0] < 0:
            raise _BudgetExceeded
        ticket = order[index]
        best_value = None
        best_plan = None
        for counts in _enumerate(ticket, dict(zip(stations, snapshot))):
            remaining = list(snapshot)
            boxes = 0
            for station, count in zip(ticket.admitted_ids, counts):
                if count:
                    remaining[position[station]] -= count * ticket.units
                    boxes += count
            sub_value, sub_plan = solve(index + 1, tuple(remaining))
            value = (sub_value[0] + (1 if boxes else 0), sub_value[1] + boxes * ticket.units)
            plan = tuple((ticket.key, station, count)
                         for station, count in zip(ticket.admitted_ids, counts) if count) + sub_plan
            if _preferred(value, len(plan), best_value, len(best_plan) if best_plan is not None else 0, priority):
                best_value, best_plan = value, plan
        memo[state] = (best_value, best_plan)
        return best_value, best_plan

    _, chosen = solve(0, start)
    return chosen


def _reserve_coverage(order, remaining):
    placements = []
    covered = set()
    pending = list(order)
    while True:
        options = [ticket for ticket in pending if ticket.key not in covered
                   and any(remaining[station] >= ticket.units for station in ticket.admitted_ids)]
        if not options:
            break
        ticket = min(options, key=lambda item: (len(item.admitted_ids), -item.boxes, item.key))
        contests = {}
        for other in pending:
            if other.key == ticket.key or other.key in covered:
                continue
            for station in other.admitted_ids:
                contests[station] = contests.get(station, 0) + 1
        station = min((key for key in ticket.admitted_ids if remaining[key] >= ticket.units),
                      key=lambda key: (-remaining[key], contests.get(key, 0), key))
        remaining[station] -= ticket.units
        placements.append((ticket.key, station, 1))
        covered.add(ticket.key)
    return placements, covered


def _fill(order, remaining, placements):
    placed = {}
    for batch, _, boxes in placements:
        placed[batch] = placed.get(batch, 0) + boxes
    for ticket in sorted(order, key=lambda item: (-item.units, item.key)):
        left = ticket.boxes - placed.get(ticket.key, 0)
        if left <= 0:
            continue
        for station in sorted(ticket.admitted_ids, key=lambda key: (-remaining[key], key)):
            if left == 0:
                break
            take = min(left, remaining[station] // ticket.units)
            if take:
                remaining[station] -= take * ticket.units
                placements.append((ticket.key, station, take))
                left -= take
    return placements


def _solve_heuristic(tickets, priority):
    order = _order(tickets)
    remaining = _capacities(tickets)
    if priority == COVERAGE_FIRST:
        placements, _ = _reserve_coverage(order, remaining)
    else:
        placements = []
    return tuple(_fill(order, remaining, placements))


def _allocate(tickets, priority, node_budget=DEFAULT_NODE_BUDGET):
    if not tickets or not _capacities(tickets):
        return ()
    if _search_size(tickets) <= EXACT_SEARCH_LIMIT:
        try:
            return _solve_exact(tickets, priority, node_budget)
        except _BudgetExceeded:
            pass
    return _solve_heuristic(tickets, priority)


def build_plan(chosen, tickets):
    lookup = {ticket.key: ticket for ticket in tickets}
    shipments = []
    for batch, station, boxes in chosen:
        if not boxes:
            continue
        ticket = lookup[batch]
        decision = next(row for row in ticket.decisions.admitted if row.key == station)
        shipments.append(Shipment(batch, station, decision.group, boxes, ticket.units,
                                  decision.evidence['handoff_minute']))
    shipments.sort(key=lambda shipment: (shipment.batch, shipment.station))
    return GroupPlan(tuple(shipments))


def solve_group(tickets, policy=COVERAGE_FIRST, node_budget=None):
    budget = DEFAULT_NODE_BUDGET if node_budget is None else node_budget
    recommended = build_plan(_allocate(tickets, policy, budget), tickets)
    frontier = [recommended]
    seen = {(len(recommended.covered), recommended.servings)}
    for other in (COVERAGE_FIRST, SERVINGS_FIRST):
        if other == policy:
            continue
        alternative = build_plan(_allocate(tickets, other, budget), tickets)
        card = (len(alternative.covered), alternative.servings)
        if card not in seen:
            frontier.append(alternative)
            seen.add(card)
    frontier.sort(key=lambda plan: (-len(plan.covered), -plan.servings, plan.plan_id))
    return recommended, tuple(frontier)


def verify_plan(plan, tickets):
    lookup = {ticket.key: ticket for ticket in tickets}
    boxes = {}
    servings = {}
    for shipment in plan.shipments:
        if shipment.batch not in lookup:
            raise ValueError('分配引用了未知批单')
        if shipment.station not in lookup[shipment.batch].admitted_ids:
            raise ValueError('分配送往未放行站点')
        if shipment.boxes <= 0:
            raise ValueError('分配箱数应为正整数')
        boxes[shipment.batch] = boxes.get(shipment.batch, 0) + shipment.boxes
        servings[shipment.station] = servings.get(shipment.station, 0) + shipment.servings
    for ticket in tickets:
        if boxes.get(ticket.key, 0) > ticket.boxes:
            raise ValueError('分配箱数超过批单存量')
    capacities = _capacities(tickets)
    for station, used in servings.items():
        if used > capacities[station]:
            raise ValueError('站点接收份数超过容量')
    return True
