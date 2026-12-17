# MES Verify Sync

Read-only sync with VerifySystem. Every minute Odoo reads the jobs that are in progress on
each Verify line, keeps one packing report (Documents > Production Reports) per Verify job
with its shippers, outers and QC checks, and corrects the machine's product when Verify
starts a job with another product. Nothing is written to Verify.

## Who sees it

Settings administrators always see the *VerifySystem Sync* block in Settings > MES Core: the
company switch, login, password and *Who Sees VerifySystem*, the list of users with access. The
same access is the *VerifySystem* checkbox on the user form, Access Rights tab; an administrator
can switch it for any user, including themselves.

Everything else of this module is shown only to users with access, and only while *VerifySystem
Sync* is on for one of their companies. Odoo keeps the technical group *VerifySystem* in step with
both settings; it is not set by hand. Other users see MES as before: no Verify columns, popups,
charts, menus, and no packing reports, QC checks or product corrections that came from Verify. Product corrections from Verify are made only when
*Change Machine Product From Verify* is on in Settings.

## Sync method

Settings > MES Core > VerifySystem Sync > **Sync Method**. The only method today is
*Verify Portal*: Odoo logs in with the account from Settings and opens the same portal pages
as the browser (`DOM_Synchronise` page methods and the Outerbox QC form). It is not an
official API and can stop working when Verify changes its site.

An official API is added as one more class in `tools/` that implements `VerifySource`
(`active_jobs`, `job_snapshot`, `outer_qc`, `lines`, `raw_active_jobs`,
`raw_job_snapshot`) and registers itself with `@register_source`. It then appears in the
Sync Method list; nothing else changes.

## Load on Verify

All Verify requests from Odoo run one at a time (a database lock); there are no parallel
workers. One sync run per minute makes:

| Request                   | Measured                                   | When                    |
|---------------------------|--------------------------------------------|-------------------------|
| Active jobs (all lines)   | 1–3 s, 106 KB                              | every run               |
| One job snapshot          | 14–32 s; some lines did not answer in 60 s | every other run         |
| One QC form               | 6–16 s, 246 KB                             | every other run         |

So each line's shippers and outers are refreshed about every 2 × number of lines minutes.
The session cookie is kept between runs; Odoo logs in again only when Verify drops it.

## First setup

1. Settings: enable VerifySystem Sync, enter the login and password, press **Test
   Connection**, then **Load Lines From Verify**.
2. On each machine fill **Verify Line ID** (the ID, for example `219`, or the exact line
   name). Configuration > VerifySystem > Lines shows which machine each line matched.
3. Configuration > VerifySystem > Products: choose the Odoo variant for every Verify product.
   New Verify products appear here by themselves.
4. Check that a shift covers the job start times: a packing report needs a shift.

## What is filled

- **Packing report**: one per Verify job; a shift can hold several jobs, a job never two. The
  shift and date come from the batch number: `MMDDYY-001-…LS-J`, where L is the line
  (A = 10, B = 11 …), S the shift counted from the morning (the S-th shift by start hour) and J
  the job within the shift. MMDDYY is the date the job was created; of that date and the day
  before, the shift date is the one whose shift window is nearest to the job start, so a night
  shift job created after midnight stays on the night it belongs to. When the shift ends, its
  open jobs are closed with *Job End* = shift
  end; a Verify job still running after that is shown as an error on the line. Batch, order, Verify
  product and the mapped Odoo product. *Job Start* is the first scanned outer, or the shift
  start until an outer is scanned. When the line starts another job, the previous one is closed at once: its *Job End* is set to
  the new job's start until the reconciliation is found. *Job End* is then the reconciliation time: the latest return
  transaction marked *Transferred via Reconciliation* in the job's IngredientsAdd answer
  (about 2.5 s, one job per sync run, retried every 10 minutes for 3 days). It is looked up
  once the line has started another job or the shift is over; *Read Reconciliation* does it
  at once.
- **Packing against plan**: planned outers, units per outer, outers per shipper, job Rejects and
  Found as Verify counts them (job snapshot fields 1, 25/33, 23, 8, 38), next to the Rejected
  sum of the QC checks loaded in Odoo.
  The shift is taken from the first packed outer, or from the job start until an outer is
  packed. A manager can change the product or the shift; the report then shows *Changed By A
  Manager* and the sync no longer touches it. *Use Verify Product* restores it.
- A job snapshot with no outers for a job that already has outers is treated as a failed
  snapshot: the outers are not marked *Not In Last Snapshot* and the packed count is kept.
- **Shippers** with their outers. Outers with a QC check are highlighted; red when Verify shows
  Rejected above 0. The magnifier opens the check with its defects (found and rejected per
  defect), the inspector and both times Verify gives.
- **Product change**: when a new job on a line has another Verify product than the previous
  job, a correction with *Changed Via = VerifySystem* is made on the machine from the job
  start. It is skipped when the machine already has that product at that moment. A product
  that is not mapped yet waits on the line (*Product Change Waiting*) and is applied once it
  is mapped. The first job seen on a line is only remembered.
- **Times**: Verify times are read in *Verify Clock Time Zone*. When Verify gives no time,
  the time Odoo received the data is used and the record shows *Time Of Receipt*.

## Defect Types

The module loads the 64 defects of the OuterboxQC_V5 form as a tree: severity (Critical,
Major, Minor, Other Waste) > category > subgroup > defect. The records are not overwritten on
upgrade, so changes made in Odoo stay. QC lines keep the defect key of the Verify QC form
(*Verify Form Code*, for example `CrushedCones`, typos as on the form) and are linked to the
Defect Type with the same code. A key that is not in Defect Types is shown as it is and is
linked as soon as a Defect Type gets that code. *Verify ID* is kept for when Verify IDs become
known.

The 16 keys found only on the consumer pack form (OuterboxCP_V3) are added under *Not Classified*
with names made from the key: their labels, severity and category are not known yet. A key of the
same defect on another form goes to *Same Defect On Other Forms*: `MissingCones` on OuterboxCP_V3
is linked to `MajorMissingCones` of OuterboxQC_V5.

## Packing figures

- **Packed**: cones in the outers Verify recorded on the machine, by the time each outer was
  packed. Cones per outer = Verify `VT_NumItemsInOuterBox` (snapshot field 33, or its copy 25). For consumer
  packs (QC form `OuterboxCP…`) Verify sends packs per outer, so it is multiplied by *Cones Per
  Pack* of the Verify product, or by the first number of the product characteristic chosen in
  Settings, or by the number before PK in the Verify product name (3PK, 6PK). *Cones Per Outer (Override)* on the Verify product replaces the whole rule. Outers
  without a number are counted apart and shown in the popup.
- **Packing waste** = produced by the machine − packed, over the same planned working time.
  The popup lists the QC Rejected quantities per defect; what they do not explain is shown as
  *Not accounted*.
- **Packed OEE** = packed cones / (Ideal Capacity × planned working time), the same base as
  the machine OEE with produced replaced by packed.
- Shown in: machine list and form, Supervisor Dashboard (OEE as *machine / packed*, Pack Waste
  with the popup), Shift Analytics Dashboard and Reject Analysis (Packed, Packing Waste,
  Packed OEE). The OEE popup does not include packing losses.
- **Packing Defects** chart on the machine form: Rejected per hour or day, in total, by group or
  for one defect.
- Kiosk (users with VerifySystem access, machines linked to a line):
  - the main chart and the Custom Chart use the chart's own intervals (5 minutes to 2 hours):
    - *Packed* button: line of cones packed per interval, on the main axis, independent of the defect bars;
    - Total / By Group / One Defect: cones rejected at packing as stacked bars on the main (left) axis;
      clicking the active button hides them;
    - *Separate axis*: the defect bars move to their own axis on the right;
    - with *Rate/h* both are per hour;
  - OEE tile *machine / packed*; *Packed* under Produced, *Packed Losses* under Waste Losses (click: the
    defects recorded by the packer), *machine / packed* in both Avg Produced/h tiles, *Top Defect* (most
    cones rejected at packing) under Top Rejection;
  - Previous Shift: OEE *machine / packed*, *Pack Waste*, Prod/h Plan and Prod/h Run *machine /
    packed*; the comparison popup has a *Defects* tab: packer defects of the previous and current shift,
    total and per planned hour, with the change per hour.

Live figures lag behind the floor by the time since the line's last job snapshot.

## Troubleshooting

| Symptom                                   | Where to look                                                  |
|-------------------------------------------|----------------------------------------------------------------|
| Nothing comes in                          | Settings: Last Verify Error                                     |
| A line never gets shippers                | Lines: Last Error (for example a timeout of the job snapshot)  |
| QC check without defects                  | QC check: Defect Details state and Detail Error                |
| Field names look wrong                    | Lines: Download Raw Verify Data, compare with the parser keys  |
