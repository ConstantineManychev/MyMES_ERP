import re

MIN_PART_LENGTH = 3
COMMON_WORDS = {
    'test', 'admin', 'administrator', 'operator', 'technician', 'manager', 'supervisor', 'user', 'kiosk',
    'machine', 'shift', 'night', 'day', 'morning', 'afternoon', 'team', 'maintenance', 'service', 'support',
    'quality', 'production', 'line', 'stop', 'start', 'general', 'system', 'office', 'store', 'stock',
}


def vocabulary_words(texts):
    return {word.lower() for text in texts for word in re.findall(r'[^\W\d_]{%s,}' % MIN_PART_LENGTH, text or '')}


def name_parts(name):
    return [part for part in re.split(r'[\s\-]+', name or '') if len(part) >= MIN_PART_LENGTH]


class Pseudonymizer:

    def __init__(self, people, vocabulary=()):
        common = COMMON_WORDS | {word.lower() for word in vocabulary}
        terms = {}
        part_owners = {}
        for person_id, name in people:
            full = ' '.join((name or '').split())
            if len(full) >= MIN_PART_LENGTH:
                terms[full.lower()] = person_id
            for part in name_parts(full):
                part_owners.setdefault(part.lower(), set()).add(person_id)
        for part, owners in part_owners.items():
            if len(owners) == 1 and part not in terms and part not in common:
                terms[part] = next(iter(owners))
        self.codes = terms
        ordered = sorted(terms, key=len, reverse=True)
        self.pattern = re.compile(
            r'(?<![\w\[])(' + '|'.join(r'\s+'.join(re.escape(piece) for piece in term.split(' '))
                                      for term in ordered) + r')(?![\w\]])',
            re.IGNORECASE) if ordered else None

    def text(self, value):
        if not self.pattern or not value:
            return value
        return self.pattern.sub(lambda match: '[E%s]' % self.codes[' '.join(match.group(1).lower().split())], value)

    def data(self, value):
        if isinstance(value, str):
            return self.text(value)
        if isinstance(value, dict):
            return {key: self.data(item) for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.data(item) for item in value]
        return value
