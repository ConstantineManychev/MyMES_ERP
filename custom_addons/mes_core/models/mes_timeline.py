from bisect import bisect_right
from datetime import datetime
from heapq import heappop, heappush

FAR_FUTURE = datetime(9999, 1, 1)


def intersect(intervals, start, end):
    return [(max(span_start, start), min(span_end, end))
            for span_start, span_end in intervals if span_start < end and span_end > start]


def flatten_layer(spans):
    ordered = sorted(((start, end or FAR_FUTURE, value) for start, end, value in spans
                      if start and start < (end or FAR_FUTURE)), key=lambda span: span[0])
    boundaries = sorted({moment for start, end, _value in ordered for moment in (start, end)})
    flat = []
    active = []
    position = 0
    for left, right in zip(boundaries, boundaries[1:]):
        while position < len(ordered) and ordered[position][0] <= left:
            _start, end, value = ordered[position]
            heappush(active, (-position, end, value))
            position += 1
        while active and active[0][1] <= left:
            heappop(active)
        if not active:
            continue
        value = active[0][2]
        if flat and flat[-1][1] == left and flat[-1][2] == value:
            flat[-1] = (flat[-1][0], right, value)
        else:
            flat.append((left, right, value))
    return flat


def value_at(flat, starts, moment):
    index = bisect_right(starts, moment) - 1
    if index >= 0 and flat[index][1] > moment:
        return flat[index][2]
    return None


def cut_timeline(start, end, layers):
    if end <= start:
        return []
    flats = [flatten_layer(layer) for layer in layers]
    starts = [[span[0] for span in flat] for flat in flats]
    points = {start, end}
    for flat in flats:
        for span_start, span_end, _value in flat:
            points.update(moment for moment in (span_start, span_end) if start < moment < end)
    ordered = sorted(points)
    segments = []
    for left, right in zip(ordered, ordered[1:]):
        values = tuple(value_at(flat, flat_starts, left) for flat, flat_starts in zip(flats, starts))
        if segments and segments[-1][2] == values:
            segments[-1] = (segments[-1][0], right, values)
        else:
            segments.append((left, right, values))
    return segments


def clip_segments(segments, intervals, project=None):
    starts = [segment[0] for segment in segments]
    pieces = []
    for interval_start, interval_end in sorted(intervals):
        index = max(bisect_right(starts, interval_start) - 1, 0)
        while index < len(segments) and segments[index][0] < interval_end:
            segment_start, segment_end, values = segments[index]
            piece_start, piece_end = max(segment_start, interval_start), min(segment_end, interval_end)
            if piece_start < piece_end:
                key = project(values) if project else values
                if pieces and pieces[-1][1] == piece_start and pieces[-1][2] == key:
                    pieces[-1] = (pieces[-1][0], piece_end, key)
                else:
                    pieces.append((piece_start, piece_end, key))
            index += 1
    return pieces


def piece_overlaps(pieces, starts, start, end):
    index = max(bisect_right(starts, start) - 1, 0)
    while index < len(pieces) and pieces[index][0] < end:
        piece_start, piece_end, key = pieces[index]
        seconds = (min(piece_end, end) - max(piece_start, start)).total_seconds()
        if seconds > 0:
            yield key, seconds
        index += 1


def seconds_by_key(intervals, pieces):
    starts = [piece[0] for piece in pieces]
    totals = {}
    for start, end in intervals:
        for key, seconds in piece_overlaps(pieces, starts, start, end):
            totals[key] = totals.get(key, 0.0) + seconds
    return totals


def changed_login_regions(before, after):
    old_workcenter, old_employee, old_start, old_end = before
    new_workcenter, new_employee, new_start, new_end = after
    if (old_workcenter, old_employee) != (new_workcenter, new_employee):
        return [(old_workcenter, old_start, old_end), (new_workcenter, new_start, new_end)]
    regions = []
    if old_start != new_start:
        regions.append((new_workcenter, min(old_start, new_start), max(old_start, new_start)))
    if old_end != new_end:
        regions.append((new_workcenter, min(old_end, new_end), max(old_end, new_end)))
    return regions
