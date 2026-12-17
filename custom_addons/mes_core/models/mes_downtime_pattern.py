from datetime import datetime, time, timedelta

DAY_MINUTES = 1440
WEEK_MINUTES = 7 * DAY_MINUTES


def merge_spans(spans):
    merged = []
    for start, end in sorted(spans):
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


def weekly_pattern(lines):
    spans = [(int(weekday) * DAY_MINUTES + round(hour_from * 60), int(weekday) * DAY_MINUTES + round(hour_to * 60))
             for weekday, hour_from, hour_to in lines if hour_to > hour_from]
    merged = merge_spans(spans)
    if not merged:
        return []
    if merged == [(0, WEEK_MINUTES)]:
        return [(0, WEEK_MINUTES)]
    if len(merged) > 1 and merged[0][0] == 0 and merged[-1][1] == WEEK_MINUTES:
        first = merged.pop(0)
        last = merged.pop()
        merged.append((last[0], WEEK_MINUTES + first[1]))
    return [(start, end - start) for start, end in merged]


def week_monday(day):
    return day - timedelta(days=day.weekday())


def weekly_occurrences(pattern, first_day, last_day):
    occurrences = []
    monday = week_monday(first_day) - timedelta(days=7)
    while monday <= last_day:
        week_start = datetime.combine(monday, time(0, 0))
        for offset, length in pattern:
            local_start = week_start + timedelta(minutes=offset)
            occurrences.append((local_start, local_start + timedelta(minutes=length), offset))
        monday += timedelta(days=7)
    return occurrences


def chain_to_lines(offset, length):
    lines = []
    position = offset % WEEK_MINUTES
    remaining = length
    while remaining > 0:
        weekday, minute = divmod(position, DAY_MINUTES)
        piece = min(remaining, DAY_MINUTES - minute)
        lines.append((weekday % 7, minute / 60.0, (minute + piece) / 60.0))
        position = (position + piece) % WEEK_MINUTES
        remaining -= piece
    return lines


def line_inside_chain(line, offset, length):
    weekday, hour_from, hour_to = line
    start = int(weekday) * DAY_MINUTES + round(hour_from * 60)
    end = int(weekday) * DAY_MINUTES + round(hour_to * 60)
    for shift in (0, WEEK_MINUTES):
        if offset <= start + shift and end + shift <= offset + length:
            return True
    return False


def replace_chain(lines, offset, length, new_offset, new_length):
    kept = [line for line in lines if not line_inside_chain(line, offset, length)]
    return kept, chain_to_lines(new_offset, new_length)


def interval_difference(first, second):
    if not first:
        return [second] if second else []
    if not second:
        return [first]
    pieces = []
    for (a_start, a_end), (b_start, b_end) in ((first, second), (second, first)):
        if a_start < b_start:
            pieces.append((a_start, min(a_end, b_start)))
        if a_end > b_end:
            pieces.append((max(a_start, b_end), a_end))
    return [(start, end) for start, end in merge_spans(pieces) if start < end]


def day_lines(days, minute_from, minute_to):
    length = (minute_to - minute_from) % DAY_MINUTES or DAY_MINUTES
    lines = []
    for day in sorted({int(day) % 7 for day in days}):
        lines += chain_to_lines(day * DAY_MINUTES + minute_from, length)
    return lines


def block_lines(day_from, minute_from, day_to, minute_to):
    offset = int(day_from) * DAY_MINUTES + minute_from
    length = (int(day_to) * DAY_MINUTES + minute_to - offset) % WEEK_MINUTES or WEEK_MINUTES
    return chain_to_lines(offset, length)


def chain_bounds(offset, length):
    end = (offset + length) % WEEK_MINUTES
    return {
        'from_day': offset // DAY_MINUTES,
        'from_minute': offset % DAY_MINUTES,
        'to_day': end // DAY_MINUTES,
        'to_minute': end % DAY_MINUTES,
        'minutes': length,
    }


def overlap_seconds(start, end, period_start, period_end):
    return max(0.0, (min(end, period_end) - max(start, period_start)).total_seconds())


def week_minute(moment):
    return moment.weekday() * DAY_MINUTES + moment.hour * 60 + moment.minute


def pattern_covers(pattern, moment):
    position = week_minute(moment)
    return any(offset <= position + shift < offset + length
               for offset, length in pattern for shift in (0, WEEK_MINUTES))
