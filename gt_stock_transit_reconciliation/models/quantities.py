"""Shared physical calculation; no stock writes and no journey attribution."""


def physical_quantities(uom, dispatched, received, dispatch_reversed=0, receipt_reversed=0):
    net_dispatched = dispatched - dispatch_reversed
    net_received = received - receipt_reversed
    difference = uom.round(net_dispatched - net_received) if uom else 0
    return {'net_dispatched': net_dispatched, 'net_received': net_received,
            'outstanding': max(difference, 0), 'excess': max(-difference, 0)}
