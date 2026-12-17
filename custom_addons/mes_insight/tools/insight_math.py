import math
import re
from datetime import timedelta

MAD_SCALE = 1.4826
MIN_SAMPLES = 10
DEVIATION_RATIO = 1.2
Z_WARNING = 2.0
Z_CRITICAL = 3.0
BAD_LEVELS = ('warning', 'critical', 'new')
GOOD_LEVELS = ('normal', 'improved')
LEVEL_RANK = {'insufficient': 0, 'improved': 1, 'normal': 2, 'warning': 3, 'new': 4, 'critical': 5}
EFFECT_DROP = 0.3
LINK_THRESHOLD = 0.3
NUMBER_PATTERN = re.compile(r'(?<![\w.])-?\d+(?:[.,]\d+)?(?![\w])')
REFERENCE_PATTERN = re.compile(r'\[([A-Z]{1,3}\d+)\]')
WHEEL_PATTERN = re.compile(r'\b(?:wheel|whl|w)\s*-?\s*(\d{1,2})\b', re.IGNORECASE)
MODULE_PATTERN = re.compile(r'\b(?:module|mod|station|stn|s)\s*-?\s*(\d{1,2})\b', re.IGNORECASE)
DATE_PATTERN = re.compile(r'\b(\d{4})-(\d{2})-(\d{2})\b')
MACHINE_MENTION_PATTERN = re.compile(
    r'(?:\b[MМ](?:/C)?\s?-?|\bmachine\s+(?:no\.?\s*)?|\bмашин\w*\s+(?:№\s*)?)(\d{1,2})\b', re.IGNORECASE)


def text_targets(text):
    wheel = WHEEL_PATTERN.search(text or '')
    module = MODULE_PATTERN.search(text or '')
    return {
        'wheel': int(wheel.group(1)) if wheel else 0,
        'module': int(module.group(1)) if module else 0,
    }


def date_variants(text):
    variants = set()
    for year, month, day in DATE_PATTERN.findall(text or ''):
        for day_text in {day, day.lstrip('0')}:
            for month_text in {month, month.lstrip('0')}:
                variants.add('%s.%s' % (day_text, month_text))
                variants.add('%s.%s' % (month_text, day_text))
    return variants


def mentioned_machines(text):
    return sorted({int(number) for number in MACHINE_MENTION_PATTERN.findall(text or '')})


def mentions_wheel(name, wheel):
    return any(int(found) == int(wheel) for found in WHEEL_PATTERN.findall(name or ''))


def median(values):
    ordered = sorted(values)
    count = len(ordered)
    if not count:
        return 0.0
    middle = count // 2
    if count % 2:
        return float(ordered[middle])
    return (ordered[middle - 1] + ordered[middle]) / 2.0


def robust_spread(values):
    center = median(values)
    return center, MAD_SCALE * median([abs(value - center) for value in values])


def baseline(history):
    center, spread = robust_spread(history) if history else (0.0, 0.0)
    return {'center': center, 'spread': spread, 'samples': len(history), 'all_zero': not any(history)}


def assess_against(current, base, floor, material, saving):
    center, spread = base['center'], base['spread']
    if base['samples'] < MIN_SAMPLES:
        return center, spread, 0.0, 'insufficient'
    scale = max(spread, floor)
    z = (current - center) / scale if scale > 0 else 0.0
    if current > 0 and base['all_zero']:
        return center, spread, z, 'new' if material else 'normal'
    if current > center * DEVIATION_RATIO and material:
        if z >= Z_CRITICAL:
            return center, spread, z, 'critical'
        if z >= Z_WARNING:
            return center, spread, z, 'warning'
    if center > 0 and current * DEVIATION_RATIO <= center and saving and z <= -Z_WARNING:
        return center, spread, z, 'improved'
    return center, spread, z, 'normal'


def assess_robust(current, history, floor, material, saving):
    return assess_against(current, baseline(history), floor, material, saving)


def worst_level(levels):
    return max(levels, key=lambda item: (LEVEL_RANK[item[0]], item[1]))


def step_episode(episode, level, close_after):
    if level == 'insufficient':
        return episode, None
    if episode is None:
        if level in BAD_LEVELS:
            return {'bad': 1, 'streak': 0, 'state': 'open'}, 'open'
        return None, None
    if level in BAD_LEVELS:
        return dict(episode, bad=episode['bad'] + 1, streak=0), 'bad'
    streak = episode['streak'] + 1
    if streak >= close_after:
        return dict(episode, streak=streak, state='closed'), 'close'
    return dict(episode, streak=streak), 'normal'


def subject_targets(subject):
    return {
        'count': subject.get('count'),
        'event': subject.get('event'),
        'part': subject.get('part'),
        'piece': subject.get('piece'),
        'wheel': subject.get('wheel') or None,
        'module': subject.get('module') or None,
    }


def target_score(action, subject):
    targets = subject_targets(subject)
    known = [key for key in ('count', 'event', 'part', 'piece', 'wheel', 'module') if action.get(key)]
    if not known:
        return 0.15
    if action.get('count') and action['count'] == targets['count']:
        return 1.0
    if action.get('event') and action['event'] == targets['event']:
        return 1.0
    if action.get('piece') and action['piece'] == targets['piece']:
        return 0.85
    if action.get('wheel') and action['wheel'] == targets['wheel']:
        if action.get('module') and action['module'] == targets['module']:
            return 0.85
        if not action.get('module'):
            return 0.5
    if action.get('part') and action['part'] == targets['part'] and not action.get('piece') \
            and not action.get('module'):
        return 0.6
    return 0.0


def time_score(moment, start, end, after_hours, now):
    finish = end or now
    if start <= moment <= finish:
        return 1.0
    if end and finish < moment <= finish + timedelta(hours=after_hours):
        lag = (moment - finish).total_seconds() / 3600.0
        return 1.0 - 0.5 * lag / after_hours if after_hours else 0.5
    return 0.0


def best_links(action, episodes, after_hours, now):
    scored = []
    for episode in episodes:
        by_target = target_score(action, episode['subject'])
        by_time = time_score(action['moment'], episode['start'], episode['end'], after_hours, now)
        score = round(by_target * by_time, 3)
        if score >= LINK_THRESHOLD:
            scored.append((score, by_target, by_time, episode['id']))
    return sorted(scored, key=lambda item: (-item[0], -item[3]))


METRIC_FLOORS = {'stops_per_hour': 'stops_per_hour', 'downtime_pct': 'downtime_pct', 'rate': 'waste_per_hour'}


def effect_class(before, after, bases, floors, material):
    if len(before) < 2:
        return 'no_data', None
    rows = []
    for metric, base in bases.items():
        rate_before = median([values[metric] for values in before])
        rate_after = median([values[metric] for values in after]) if after else None
        top = base['center'] + max(base['spread'], floors.get(METRIC_FLOORS.get(metric, metric), 0.0))
        rows.append({'metric': metric, 'before': rate_before, 'after': rate_after, 'normal_top': top,
                     'excess': rate_before / top if top > 0 else (float('inf') if rate_before > 0 else 0.0)})
    worst = max(rows, key=lambda row: row['excess'])
    if len(after) < 2:
        return 'pending', dict(worst, after=None)
    active = [row for row in rows if row['before'] > row['normal_top']]
    if not active:
        return 'not_active', worst
    for row in sorted(active, key=lambda item: -item['excess']):
        dropped = row['after'] <= row['before'] * (1.0 - EFFECT_DROP)
        if dropped and (row['after'] <= row['normal_top'] or material(row['metric'], row['before'] - row['after'])):
            return 'confirmed', row
    return 'no_effect', max(active, key=lambda row: row['excess'])


def durability_class(effect, run_days, returned, durable_days):
    if effect in ('no_data', 'not_active'):
        return False
    if effect == 'no_effect':
        return 'no_effect'
    if returned and run_days < durable_days:
        return 'temporary'
    if run_days >= durable_days:
        return 'durable'
    return 'pending'


def subtract_intervals(spans, holes):
    result = []
    for start, end in spans:
        pieces = [(start, end)]
        for hole_start, hole_end in holes:
            next_pieces = []
            for piece_start, piece_end in pieces:
                if hole_end <= piece_start or hole_start >= piece_end:
                    next_pieces.append((piece_start, piece_end))
                    continue
                if hole_start > piece_start:
                    next_pieces.append((piece_start, hole_start))
                if hole_end < piece_end:
                    next_pieces.append((hole_end, piece_end))
            pieces = next_pieces
        result += pieces
    return result


def overlap(spans, start, end):
    return sum(max(0.0, (min(end, span_end) - max(start, span_start)).total_seconds())
               for span_start, span_end in spans)


def inside(spans, moment):
    return any(span_start <= moment < span_end for span_start, span_end in spans)


def compare_rate(own_value, peer_value, own_n, peer_n, min_n, excess, material):
    if own_n < min_n or peer_n < min_n or peer_value <= 0 and own_value <= 0:
        return 'neutral'
    if peer_value > 0 and own_value >= peer_value * 1.5 and excess >= material:
        return 'gap'
    if own_value <= peer_value * 0.67 and -excess >= material:
        return 'strength'
    return 'neutral'


def number_variants(value):
    variants = set()
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return variants
    for digits in range(0, 4):
        rounded = round(float(value), digits)
        text = ('%.' + str(digits) + 'f') % rounded
        variants.add(text)
        variants.add(text.rstrip('0').rstrip('.') if '.' in text else text)
    variants.add(str(abs(int(round(value)))))
    return {variant.lstrip('-') for variant in variants}


def collect_numbers(data, found=None):
    found = set() if found is None else found
    if isinstance(data, dict):
        for value in data.values():
            collect_numbers(value, found)
    elif isinstance(data, (list, tuple)):
        for value in data:
            collect_numbers(value, found)
    elif isinstance(data, (int, float)) and not isinstance(data, bool):
        found |= number_variants(data)
    elif isinstance(data, str):
        for match in NUMBER_PATTERN.findall(data):
            found.add(match.replace(',', '.').lstrip('-'))
        found |= date_variants(data)
        found |= {str(int(hour)) for hour in re.findall(r'\b(\d{1,2}):\d{2}\b', data)}
    return found


def collect_references(data, found=None):
    found = set() if found is None else found
    if isinstance(data, dict):
        for key, value in data.items():
            if key == 'ref' and isinstance(value, str):
                found.add(value)
            collect_references(value, found)
    elif isinstance(data, (list, tuple)):
        for value in data:
            collect_references(value, found)
    return found


def unknown_numbers(text, allowed):
    stripped = REFERENCE_PATTERN.sub(' ', text or '')
    missing = []
    for match in NUMBER_PATTERN.findall(stripped):
        number = match.replace(',', '.').lstrip('-')
        if number not in allowed:
            missing.append(match)
    return missing


def unknown_references(text, allowed):
    return [reference for reference in REFERENCE_PATTERN.findall(text or '') if reference not in allowed]


def slope(points):
    count = len(points)
    if count < 2:
        return 0.0
    mean_x = sum(x for x, _y in points) / count
    mean_y = sum(y for _x, y in points) / count
    spread = sum((x - mean_x) ** 2 for x, _y in points)
    if not spread:
        return 0.0
    return sum((x - mean_x) * (y - mean_y) for x, y in points) / spread


def direction(current, reference, tolerance=0.2):
    if reference <= 0:
        return 'up' if current > 0 else 'flat'
    if current >= reference * (1.0 + tolerance):
        return 'up'
    if current <= reference * (1.0 - tolerance):
        return 'down'
    return 'flat'
