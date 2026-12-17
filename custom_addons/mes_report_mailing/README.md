# MES Report Mailing

Sends MES reports by email on a schedule.

## Saved reports

Open Shift Analytics Dashboard, Reject Analysis or Alarms Explorer, set the machines, rows,
columns and measures, and press **Save For Report Mailing**. The form's options are saved.
The start and end dates are not stored: every time the mailing is sent they are set from the
period counted back from that moment. A saved report uses the mailing's period or its own
(for example Last N Days = 2). *Edit Filters* on a saved report opens the
form again with the saved options.

Stop Analysis, Run Analysis, OEE By Product and Process Events are added in Analytics >
Report Mailings > Saved Reports; they use the rows, columns and measures of their pivot view
and can be limited to some machines.

A saved report can be in several mailings.

## Mailings

- **Reports**: one or more saved reports; all come in one email, each as a table in the text
  and as a sheet of one Excel file.
- **Period**: today, yesterday, last N days including today, up to the moment of sending
  (2 = yesterday and today), X days from N days ago (N = 0 is today; X = 3, N = 7 is the three
  days that began a week ago), this week, last week, this month, last month. A day starts at
  the start of the first shift; a period never ends after the moment of sending.
- **Send**: every day, every week on a day, every month on a day (1–28), from the given local
  hour. The job checks every 15 minutes.
- **Recipients**: any users, and other addresses. A user can be in several mailings.
- **Run As**: the reports are built with this user's rights; with VerifySystem the Verify
  columns are included. Only an MES administrator can choose another user, and only an MES
  administrator can change, preview, send or delete a mailing that runs as someone else. Each
  report is built inside a savepoint that is rolled back once its table is read, so nothing is
  left in the database and the user's report open on screen is not touched.
- **Preview** builds the email and the Excel file without sending; **Send Now** sends at once.
- **Last Sent** is set only when the email server accepted the email. **Last Attempt** is set on
  every try; a failed mailing is tried again the next day and the reason is in **Last Error**.
- Text cells go to Excel as text: a value that starts with `=` is not turned into a formula and
  addresses are not turned into links.
