from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
import json

from ..handover_clearance.contracts import Eligibility
from ..surplus_descriptor.contracts import SurplusOrder


class GroupError(ValueError):
    """整组分配请求无法成立时的可读错误。"""


@dataclass(frozen=True, slots=True)
class BatchTicket:
    key: str
    label: str
    order: SurplusOrder
    decisions: Eligibility

    @property
    def boxes(self):
        return self.order.surplus_lot['boxes']

    @property
    def units(self):
        return self.order.surplus_lot['units']

    @property
    def admitted_ids(self):
        return tuple(sorted(decision.key for decision in self.decisions.admitted))


@dataclass(frozen=True, slots=True)
class StationSlot:
    key: str
    title: str
    group: str
    capacity: int

    def as_receipt(self, used, loads):
        return {'id':self.key,'title':self.title,'group':self.group,
                'capacity_units':self.capacity,'used_units':used,'remaining_units':self.capacity-used,
                'loads':loads}


@dataclass(frozen=True, slots=True)
class Shipment:
    batch: str
    station: str
    group: str
    boxes: int
    units: int
    handoff_minute: int

    @property
    def servings(self):
        return self.boxes*self.units

    def as_receipt(self):
        return {'batch':self.batch,'station':self.station,'group':self.group,'boxes':self.boxes,
                'units':self.units,'servings':self.servings,'handoff_minute':self.handoff_minute}


def signature(shipments):
    return tuple(sorted((shipment.batch,shipment.station,shipment.boxes) for shipment in shipments))


def digest(shipments):
    raw=json.dumps(signature(shipments),ensure_ascii=False,separators=(',',':')).encode('utf-8')
    return sha256(raw).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class GroupPlan:
    shipments: tuple[Shipment, ...]

    @property
    def servings(self):
        return sum(shipment.servings for shipment in self.shipments)

    @property
    def covered(self):
        return frozenset(shipment.batch for shipment in self.shipments)

    @property
    def box_counts(self):
        tally={}
        for shipment in self.shipments:
            tally[shipment.batch]=tally.get(shipment.batch,0)+shipment.boxes
        return tally

    @property
    def plan_id(self):
        return digest(self.shipments)

    def as_receipt(self):
        return {'plan_id':self.plan_id,'covered_batches':len(self.covered),'servings':self.servings,
                'shipments':[shipment.as_receipt() for shipment in self.shipments]}


@dataclass(frozen=True, slots=True)
class GroupAllocation:
    as_of: datetime
    stamp: str
    policy: str
    tickets: tuple[BatchTicket, ...]
    stations: tuple[StationSlot, ...]
    recommended: GroupPlan
    frontier: tuple[GroupPlan, ...]
    fingerprint: str

    @property
    def allocation_id(self):
        return self.fingerprint[:16]

    def _batch_receipts(self):
        tally=self.recommended.box_counts
        lines=[]
        for ticket in self.tickets:
            boxed=tally.get(ticket.key,0)
            admitted=ticket.admitted_ids
            lines.append({'key':ticket.key,'label':ticket.label,'boxes':ticket.boxes,'units':ticket.units,
                          'admitted_stations':list(admitted),'assigned_boxes':boxed,
                          'unassigned_boxes':ticket.boxes-boxed,'servings':boxed*ticket.units,
                          'covered':boxed>0,'destinations':len(admitted)})
        return lines

    def _station_receipts(self):
        relevant={decision.key for ticket in self.tickets for decision in ticket.decisions.admitted}
        loads={slot.key:[] for slot in self.stations}
        used={slot.key:0 for slot in self.stations}
        for shipment in self.recommended.shipments:
            loads[shipment.station].append({'batch':shipment.batch,'boxes':shipment.boxes,
                                            'units':shipment.units,'servings':shipment.servings})
            used[shipment.station]+=shipment.servings
        return [slot.as_receipt(used[slot.key],loads[slot.key])
                for slot in self.stations if slot.key in relevant or used[slot.key]]

    def _tradeoffs(self):
        largest=max(self.frontier,key=lambda plan:(plan.servings,len(plan.covered),plan.plan_id))
        return {'recommended':self.recommended.plan_id,
                'max_servings_plan':{'plan_id':largest.plan_id,'covered_batches':len(largest.covered),
                                     'servings':largest.servings},
                'servings_given_up':largest.servings-self.recommended.servings,
                'batches_kept':len(self.recommended.covered)-len(largest.covered),
                'frontier':[{'plan_id':plan.plan_id,'covered_batches':len(plan.covered),
                             'servings':plan.servings} for plan in self.frontier]}

    def as_receipt(self):
        count=len(self.tickets)
        coverable=sum(1 for ticket in self.tickets if ticket.decisions.admitted)
        batch_lines=self._batch_receipts()
        batches=sum(line['assigned_boxes'] for line in batch_lines)
        return {'as_of':self.as_of.isoformat(),'snapshot_stamp':self.stamp,'policy':self.policy,
                'allocation_id':self.allocation_id,
                'batches':batch_lines,'stations':self._station_receipts(),
                'plan':[shipment.as_receipt() for shipment in self.recommended.shipments],
                'totals':{'batch_count':count,'coverable_batches':coverable,
                          'covered_batches':len(self.recommended.covered),
                          'servings':self.recommended.servings,'assigned_boxes':batches,
                          'unassigned_boxes':sum(line['unassigned_boxes'] for line in batch_lines)},
                'alternatives':[plan.as_receipt() for plan in self.frontier if plan!=self.recommended],
                'tradeoffs':self._tradeoffs()}
