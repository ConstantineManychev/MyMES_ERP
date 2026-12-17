REPORTS = {
    'shift_analytics': {
        'label': 'Shift Analytics Dashboard',
        'wizard': 'mes.analytics.wizard',
    },
    'reject_analysis': {
        'label': 'Reject Analysis',
        'wizard': 'mes.reject.report.wizard',
    },
    'alarms_explorer': {
        'label': 'Alarms Explorer',
        'wizard': 'mes.alarm.report.wizard',
    },
    'stop_analysis': {
        'label': 'Stop Analysis',
        'action': 'mes_product.action_mes_stop_analysis',
        'date_field': 'shift_date',
        'machine_field': 'workcenter_id',
    },
    'run_analysis': {
        'label': 'Run Analysis',
        'action': 'mes_product.action_mes_run_analysis',
        'date_field': 'shift_date',
        'machine_field': 'workcenter_id',
    },
    'product_oee': {
        'label': 'OEE By Product',
        'action': 'mes_product.action_mes_product_oee',
        'date_field': 'shift_date',
        'machine_field': 'workcenter_id',
    },
    'process_events': {
        'label': 'Process Events',
        'action': 'mes_core.action_mes_process_event',
        'date_field': 'date',
        'machine_field': 'machine_id',
    },
}

WIZARD_DATE_FIELDS = ('start_datetime', 'end_datetime')
SKIPPED_FIELDS = {'id', 'display_name', 'create_uid', 'create_date', 'write_uid', 'write_date', '__last_update'}


def report_selection():
    return [(key, entry['label']) for key, entry in REPORTS.items()]


def report_for_wizard(model_name):
    return next((key for key, entry in REPORTS.items() if entry.get('wizard') == model_name), None)
