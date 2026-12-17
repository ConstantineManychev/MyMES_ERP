{
    'name': 'MES Report Mailing',
    'version': '17.0.1.3.0',
    'category': 'Manufacturing/MES',
    'summary': 'Sends MES reports by email on a schedule, for a chosen period, to chosen users',
    'description': 'A mailing holds one or more saved reports (Shift Analytics, Reject Analysis, Alarms Explorer, '
                   'Stop Analysis, Run Analysis, OEE By Product, Process Events) with their filters, a period '
                   '(today, yesterday, last N days, this or last week, this or last month), a schedule and '
                   'recipients. All reports of a mailing come in one email with an Excel file. See README.md.',
    'author': 'Constantine',
    'depends': ['mail', 'mes_core', 'mes_product'],
    'external_dependencies': {'python': ['xlsxwriter']},
    'data': [
        'security/mes_report_mailing_security.xml',
        'security/ir.model.access.csv',
        'data/mes_report_mailing_cron.xml',
        'views/mes_report_mailing_views.xml',
        'views/mes_report_base_views.xml',
    ],
    'license': 'LGPL-3',
    'installable': True,
    'application': False,
}
