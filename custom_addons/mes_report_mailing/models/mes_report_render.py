from lxml import etree
from markupsafe import Markup, escape

from odoo import _, api, fields, models

COUNT = '__count'
MAX_HTML_ROWS = 60
MAX_HTML_CELLS = 30
MAX_LIST_ROWS = 2000
CELL = 'border:1px solid #dee2e6;padding:3px 6px;'
HEAD = CELL + 'background:#f1f3f5;font-weight:600;'
NUMBER = CELL + 'text-align:right;white-space:nowrap;'
TOTAL = NUMBER + 'background:#f8f9fa;font-weight:600;'


class MesReportRender(models.AbstractModel):
    _name = 'mes.report.render'
    _description = 'Report Tables For Mailings'

    @api.model
    def _view_id(self, action, view_type):
        return next((view_id for view_id, kind in action.get('views') or [] if kind == view_type and view_id), False)

    @api.model
    def _arch(self, model, view_id, view_type):
        views = model.get_views([(view_id or False, view_type)])
        return etree.fromstring(views['views'][view_type]['arch'])

    @api.model
    def _pivot_spec(self, model, action):
        context = action.get('context') or {}
        if isinstance(context, str):
            context = {}
        arch = self._arch(model, self._view_id(action, 'pivot'), 'pivot')
        rows, cols, measures = [], [], []
        for node in arch.iter('field'):
            name = node.get('name')
            spec = f"{name}:{node.get('interval')}" if node.get('interval') else name
            kind = node.get('type')
            if kind == 'row':
                rows.append(spec)
            elif kind == 'col':
                cols.append(spec)
            elif kind == 'measure':
                measures.append(name)
        rows = list(context.get('pivot_row_groupby') or rows)
        cols = list(context.get('pivot_column_groupby') or cols)
        measures = [name for name in (context.get('pivot_measures') or measures or [COUNT])
                    if name == COUNT or name in model._fields]
        return rows, cols, measures or [COUNT]

    @api.model
    def _label(self, model, spec, value):
        name = spec.split(':')[0]
        field = model._fields.get(name)
        if value is False or value is None:
            return _("None")
        if field is None:
            return str(value)
        if field.type == 'many2one':
            return value[1] if isinstance(value, (list, tuple)) else str(value)
        if field.type == 'selection':
            return dict(field._description_selection(self.env)).get(value, str(value))
        if field.type == 'boolean':
            return _("Yes") if value else _("No")
        return str(value)

    @api.model
    def _measure_label(self, model, name):
        return _("Count") if name == COUNT else model._fields[name].string

    @api.model
    def _groups(self, model, domain, groupby, measures):
        fields_list = [name for name in measures if name != COUNT]
        result = {}
        for group in model.read_group(domain, fields_list, groupby, lazy=False):
            key = tuple(self._label(model, spec, group.get(spec)) for spec in groupby)
            result[key] = {name: group.get(name if name != COUNT else '__count') or 0 for name in measures}
        return result

    @api.model
    def _pivot_table(self, model, domain, action):
        rows, cols, measures = self._pivot_spec(model, action)
        cells = self._groups(model, domain, rows + cols, measures)
        row_keys = sorted({key[:len(rows)] for key in cells})
        col_keys = sorted({key[len(rows):] for key in cells}) if cols else []
        return {
            'kind': 'pivot',
            'row_titles': [model._fields[spec.split(':')[0]].string if spec.split(':')[0] in model._fields else spec
                           for spec in rows],
            'measures': [(name, self._measure_label(model, name)) for name in measures],
            'rows': row_keys,
            'cols': col_keys,
            'cells': cells,
            'row_totals': self._groups(model, domain, rows, measures) if cols else {},
            'col_totals': self._groups(model, domain, cols, measures) if rows else {},
            'total': self._groups(model, domain, [], measures).get((), {name: 0 for name in measures}),
            'split': len(rows),
        }

    @api.model
    def _cell(self, record, name):
        field = record._fields[name]
        value = record[name]
        if field.type in ('integer', 'float', 'monetary'):
            return value
        if field.type == 'many2one':
            return value.display_name or ''
        if field.type in ('one2many', 'many2many'):
            return ', '.join(value.mapped('display_name'))
        if field.type == 'datetime':
            return fields.Datetime.context_timestamp(record, value).strftime('%Y-%m-%d %H:%M') if value else ''
        if field.type == 'date':
            return fields.Date.to_string(value) if value else ''
        if field.type == 'selection':
            return dict(field._description_selection(self.env)).get(value, '') if value else ''
        if field.type == 'boolean':
            return _("Yes") if value else _("No")
        return value or ''

    @api.model
    def _list_table(self, model, domain, action):
        arch = self._arch(model, self._view_id(action, 'tree'), 'tree')
        names = [node.get('name') for node in arch.iter('field')
                 if node.get('name') in model._fields and node.get('column_invisible') not in ('1', 'True', 'true')
                 and node.get('invisible') not in ('1', 'True', 'true')]
        records = model.search(domain, limit=MAX_LIST_ROWS)
        rows = [[self._cell(record, name) for name in names] for record in records]
        return {
            'kind': 'list',
            'headers': [model._fields[name].string for name in names],
            'records': rows,
            'more': model.search_count(domain) > len(records),
        }

    @api.model
    def _build_table(self, model, domain, action):
        modes = (action.get('view_mode') or 'tree').split(',')
        if 'pivot' in modes:
            return self._pivot_table(model, domain, action)
        return self._list_table(model, domain, action)

    @staticmethod
    def _number(value):
        if isinstance(value, float):
            return f"{value:,.1f}" if abs(value) < 100 else f"{value:,.0f}"
        return f"{value:,}" if isinstance(value, int) else str(value)

    @api.model
    def _html(self, table):
        if table['kind'] == 'list':
            return self._html_list(table)
        measures = table['measures']
        cols = table['cols']
        wide = len(cols) * len(measures) > MAX_HTML_CELLS
        shown_cols = [] if wide else cols
        parts = ['<table style="border-collapse:collapse;font-size:12px;margin-bottom:6px;">', '<tr>']
        parts.append(f'<th style="{HEAD}" rowspan="2">{escape(" / ".join(table["row_titles"]) or _("Total"))}</th>')
        for col in shown_cols:
            parts.append(f'<th style="{HEAD}" colspan="{len(measures)}">{escape(" / ".join(col) or _("Total"))}</th>')
        if cols:
            parts.append(f'<th style="{HEAD}" colspan="{len(measures)}">{escape(_("Total"))}</th>')
        parts.append('</tr><tr>')
        for _col in shown_cols + ([()] if cols else []):
            for _name, label in measures:
                parts.append(f'<th style="{HEAD}">{escape(label)}</th>')
        if not cols:
            for _name, label in measures:
                parts.append(f'<th style="{HEAD}">{escape(label)}</th>')
        parts.append('</tr>')
        for row in table['rows'][:MAX_HTML_ROWS]:
            parts.append(f'<tr><td style="{CELL}">{escape(" / ".join(row) or _("Total"))}</td>')
            for col in shown_cols:
                values = table['cells'].get(row + col, {})
                for name, _label in measures:
                    parts.append(f'<td style="{NUMBER}">{escape(self._number(values.get(name, "")))}</td>')
            totals = table['row_totals'].get(row) if cols else table['cells'].get(row)
            for name, _label in measures:
                parts.append(f'<td style="{TOTAL}">{escape(self._number((totals or {}).get(name, "")))}</td>')
            parts.append('</tr>')
        parts.append(f'<tr><td style="{HEAD}">{escape(_("Total"))}</td>')
        for col in shown_cols:
            values = table['col_totals'].get(col, {})
            for name, _label in measures:
                parts.append(f'<td style="{TOTAL}">{escape(self._number(values.get(name, "")))}</td>')
        for name, _label in measures:
            parts.append(f'<td style="{TOTAL}">{escape(self._number(table["total"].get(name, "")))}</td>')
        parts.append('</tr></table>')
        notes = []
        if len(table['rows']) > MAX_HTML_ROWS:
            notes.append(_("%(shown)s of %(total)s rows shown.", shown=MAX_HTML_ROWS, total=len(table['rows'])))
        if wide:
            notes.append(_("Columns are summed here."))
        if notes:
            notes.append(_("The attached Excel file has the full table."))
            parts.append(f'<p style="color:#6c757d;font-size:11px;">{escape(" ".join(notes))}</p>')
        return Markup(''.join(parts))

    @api.model
    def _html_list(self, table):
        parts = ['<table style="border-collapse:collapse;font-size:12px;margin-bottom:6px;"><tr>']
        parts += [f'<th style="{HEAD}">{escape(header)}</th>' for header in table['headers']]
        parts.append('</tr>')
        for row in table['records'][:MAX_HTML_ROWS]:
            parts.append('<tr>' + ''.join(
                f'<td style="{NUMBER if isinstance(value, (int, float)) else CELL}">{escape(self._number(value))}</td>'
                for value in row) + '</tr>')
        parts.append('</table>')
        if len(table['records']) > MAX_HTML_ROWS or table['more']:
            parts.append(f'<p style="color:#6c757d;font-size:11px;">'
                         f'{escape(_("Only the first rows are shown. The attached Excel file has the rest."))}</p>')
        return Markup(''.join(parts))

    @api.model
    def _xlsx_sheet(self, workbook, name, title, period, table):
        sheet = workbook.add_worksheet(name)
        bold = workbook.add_format({'bold': True})
        head = workbook.add_format({'bold': True, 'bg_color': '#F1F3F5', 'border': 1, 'text_wrap': True})
        number = workbook.add_format({'num_format': '#,##0.0', 'border': 1})
        text = workbook.add_format({'border': 1})
        total = workbook.add_format({'num_format': '#,##0.0', 'border': 1, 'bold': True, 'bg_color': '#F8F9FA'})
        sheet.write(0, 0, title, bold)
        sheet.write(1, 0, period)
        if table['kind'] == 'list':
            for column, header in enumerate(table['headers']):
                sheet.write(3, column, header, head)
            for line, row in enumerate(table['records'], start=4):
                for column, value in enumerate(row):
                    sheet.write(line, column, value, number if isinstance(value, (int, float)) else text)
            sheet.set_column(0, max(len(table['headers']) - 1, 0), 18)
            return
        measures = table['measures']
        split = max(table['split'], 1)
        columns = table['cols'] + ([('__total__',)] if table['cols'] else [()])
        for level, title_text in enumerate(table['row_titles'] or [_("Total")]):
            sheet.write(4, level, title_text, head)
        column = split
        for col in columns:
            label = _("Total") if col in ((), ('__total__',)) else " / ".join(col)
            if len(measures) > 1:
                sheet.merge_range(3, column, 3, column + len(measures) - 1, label, head)
            else:
                sheet.write(3, column, label, head)
            for offset, (_name, measure_label) in enumerate(measures):
                sheet.write(4, column + offset, measure_label, head)
            column += len(measures)
        line = 5
        for row in table['rows']:
            for level, label in enumerate(row or (_("Total"),)):
                sheet.write(line, level, label, text)
            column = split
            for col in columns:
                if col == ('__total__',):
                    values = table['row_totals'].get(row, {})
                    style = total
                else:
                    values = table['cells'].get(row + col, {})
                    style = number
                for name, _label in measures:
                    value = values.get(name)
                    if value not in (None, ''):
                        sheet.write_number(line, column, float(value), style)
                    column += 1
            line += 1
        sheet.write(line, 0, _("Total"), head)
        column = split
        for col in columns:
            values = table['total'] if col in ((), ('__total__',)) else table['col_totals'].get(col, {})
            for name, _label in measures:
                sheet.write_number(line, column, float(values.get(name) or 0), total)
                column += 1
        sheet.set_column(0, split - 1, 28)
        sheet.set_column(split, column, 12)
        sheet.freeze_panes(5, split)
