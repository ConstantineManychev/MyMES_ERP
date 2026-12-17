import io
import re
import zipfile
from xml.etree import ElementTree

MAIN = '{http://schemas.openxmlformats.org/spreadsheetml/2006/main}'
RELATIONSHIP = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id'
PACKAGE_RELATIONSHIPS = '{http://schemas.openxmlformats.org/package/2006/relationships}'
CELL_REFERENCE = re.compile(r'([A-Z]+)(\d+)')


def column_index(letters):
    index = 0
    for letter in letters:
        index = index * 26 + ord(letter) - ord('A') + 1
    return index - 1


def text_of(node):
    return ''.join(part.text or '' for part in node.iter(f'{MAIN}t'))


def number_of(text):
    value = float(text)
    return int(value) if value.is_integer() else value


def cell_value(cell, shared):
    kind = cell.get('t')
    if kind == 'inlineStr':
        inline = cell.find(f'{MAIN}is')
        return text_of(inline) if inline is not None else None
    raw = cell.find(f'{MAIN}v')
    if raw is None or raw.text is None:
        return None
    if kind == 's':
        return shared[int(raw.text)]
    if kind == 'b':
        return raw.text == '1'
    if kind in ('str', 'e'):
        return raw.text
    try:
        return number_of(raw.text)
    except ValueError:
        return raw.text


def sheet_rows(root, shared):
    rows = []
    for row in root.iter(f'{MAIN}row'):
        values = {}
        for cell in row.iter(f'{MAIN}c'):
            match = CELL_REFERENCE.match(cell.get('r', ''))
            index = column_index(match.group(1)) if match else len(values)
            values[index] = cell_value(cell, shared)
        width = max(values) + 1 if values else 0
        rows.append(tuple(values.get(index) for index in range(width)))
    return rows


def read_xlsx_sheets(data):
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        names = set(archive.namelist())
        shared = []
        if 'xl/sharedStrings.xml' in names:
            strings = ElementTree.fromstring(archive.read('xl/sharedStrings.xml'))
            shared = [text_of(item) for item in strings.iter(f'{MAIN}si')]
        relations = ElementTree.fromstring(archive.read('xl/_rels/workbook.xml.rels'))
        targets = {item.get('Id'): item.get('Target') for item in relations.iter(f'{PACKAGE_RELATIONSHIPS}Relationship')}
        workbook = ElementTree.fromstring(archive.read('xl/workbook.xml'))
        sheets = []
        for sheet in workbook.iter(f'{MAIN}sheet'):
            target = targets.get(sheet.get(RELATIONSHIP), '').lstrip('/')
            path = target if target.startswith('xl/') else f'xl/{target}'
            if path in names:
                sheets.append((sheet.get('name'), sheet_rows(ElementTree.fromstring(archive.read(path)), shared)))
        return sheets
