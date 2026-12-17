# MES Insights

Finds machine problems shift by shift, links the repairs people did to them, measures whether a
repair held, compares operators with colleagues and writes reports with an AI model. Every number
is computed by Odoo; the AI only reads free text and phrases the results.

## Flow

1. **Detect** (hourly, about 30 minutes after a shift ends). For each closed shift report and each
   stop reason, waste count (module counts included) and the unaccounted loss
   (ideal minus good minus counted waste), the rate per run hour is compared with the median of
   the last 20 shifts of the same machine (at least 10, within 45 days). Stops are judged by how often they
   happen per run hour, not by their duration. Product is not part of the comparison. Limits come from the
   MES anomaly settings. Stop Reasons In Insights sets the role of each reason: Problem; Routine (cleaning
   and similar), judged only from the routine rate per run hour in the settings; Not A Problem (bobbin
   change, production start), never judged. Reasons excluded from the anomaly report are Not A Problem too.
   On installation the roles are proposed from the reason names.
2. **Problems and occurrences.** A problem opens on a critical or new result, or on two warnings in
   a row. While it is open it is judged against the usual level frozen at its start, so a long
   problem does not become the new normal. It closes after N normal shifts in which the machine ran.
   When it comes back, a new occurrence of the same problem opens.
3. **Fixes.** Read from MaintainX tasks (description and comments), help requests (reasons,
   comments, technician work intervals), comments on stops, installed components and one-time
   planned downtime. With an AI provider the texts are read by the model; every target id it
   returns must exist in the catalog of that machine, otherwise it is dropped. Without a provider
   the structured fields and wheel/module numbers in the text are used.
4. **Link.** A fix is linked to the occurrence on the same machine whose target matches
   (count, stop reason, piece, wheel and module, part) and whose time window contains the fix, or
   ended at most the configured hours before it. The best score wins; people can confirm or reject.
5. **Evaluate.** The median of the K shifts before the fix is compared with the K shifts after it, on the
   metrics of the problem (stops per hour and downtime for a stop reason, pieces per hour for waste), against
   the usual level frozen when the problem started. Helped: a metric that was above its usual level dropped by
   at least 30 percent and is back in the usual range, or the saving reaches the MES anomaly limits. Problem not
   active before: before the fix the metric was already in its usual range, so the fix cannot be judged (often a
   sign that the link is wrong). Durability: days on which the machine ran until the problem came back. Classes:
   durable, temporary, no effect, too early.
6. **Fix record.** Per problem, type of fix and target: how often, how many held, median days held,
   who did it.
7. **Operators.** Per machine and period, each operator against the median of the operators of that
   machine: stops and downtime per run hour, output against ideal, minutes to clear each stop reason,
   frequency per reason, waste per run hour, and fixes only one person has done. Time logged in on two
   machines at once or shared with another operator is left out; supervisors are not compared.
8. **Reports.** Report Subscriptions decide the report (daily or weekly), sections, machines,
   languages, hour and recipients (users, addresses, Discuss channels). The AI writes the lines; every
   number and every reference in its text must appear in the input data, otherwise the line falls back
   to the template text. Without a provider the template text is used.
9. **MES Assistant.** Managers and technicians can chat with MES Assistant in Discuss, or mention it
   in a channel. The model receives tool definitions (overview, shift details, tasks, problem history, fix
   search, changes, trend, KPIs, top losses, operator findings) and calls them; Odoo runs them for the asking
   user. Shift details give one day of one or more machines shift by shift with the tasks of those shifts;
   tasks give the description, comments and technician work of MaintainX tasks and help requests, and say
   when the title or text names another machine than the asset. Operator tools are offered only to MES
   managers and only in a direct chat. Answers arrive a few seconds after the question, through a cron job
   triggered by the message; each question is answered once.

   Every round of tool calls sends the whole conversation of that question again, so the cost is held down:
   at most 6 rounds, 6 calls per round and 16 per question, a repeated call is not run again, one tool result
   is cut to about 16,000 characters, the last 3 questions and answers are kept as history, and Chat Token
   Budget Per Question (120,000 by default) makes the model answer with what it has once passed.

## Who sees MES Assistant

MES settings, Show MES Assistant By Default: when on, every MES technician and manager sees it; when off,
nobody does unless their user form (Access Rights, MES Assistant) says Shown. Hidden there always hides it.
Odoo keeps the hidden group MES Assistant (AI) in line with these settings and the MES roles. Without the
group a user does not see the chat and Ask menus, cannot find the assistant in Discuss (search, mentions,
invitations), its direct chat is unpinned and it does not answer.

## Privacy

Employee names are never sent to the AI. Every text that leaves Odoo (the question, the chat history, tool
results, MaintainX and stop comments, report data) passes through one filter that replaces the full names of
employees, and first or last names that belong to only one employee, with codes such as `E17`. Odoo puts the
names back in the answers. A first name shared by several employees is left as it is, and names of people who
are not employees are not known to the filter. Every call is logged in Insights / AI Calls with exactly what was
sent, the answer, tokens and the check result.

## Replay

Replay The Last 60 Days rebuilds only that window, for the company chosen in the settings, in the background:
the button marks the company and the hourly job starts at once. The job first sets the old occurrences, shift
results and links of the window aside as replaced (not deleted) and remembers the links people confirmed or
rejected; then it judges the shift reports again in parts of 30 shifts per machine, saving after each part, and
when all are done it moves the reviewed links to the new occurrence of the same problem. When an occurrence
crosses the start of the window, the window starts at that occurrence instead. Everything older stays as it was.
The settings show the replay state, the last run and its errors.

## Run time

With Odoo workers the cron worker is stopped at limit_time_cpu and limit_time_real_cron (or limit_time_real), and
the transaction of an unfinished job is lost. The insight job therefore works within 60 percent of those limits,
saves after every part, and when time is up it stops and starts again a minute later from where it was.

## Companies

Problems, occurrences, shift results, fixes, links, fix records, operator findings, reports, subscriptions and AI
calls belong to the company of their machine and are shown only for the companies selected in the company
switcher. The hourly job runs every company; detection and fix reading are saved machine by machine and source by
source, and an error on one of them is logged and shown in the settings without stopping the others.

## Settings

MES settings, block Insights And AI: provider (Claude, ChatGPT, Gemini, Kimi, DeepSeek or any
OpenAI-compatible API), API key, Load Models to pick a model, thresholds, and Replay The Last 60 Days to
build the history after installation.

Machines: the Report Priority field on the work center (High, Normal, Normally Not Run).
