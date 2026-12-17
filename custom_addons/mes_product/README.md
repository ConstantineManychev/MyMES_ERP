# MES Product History

Records which product each machine makes and when, and puts that product on every stop,
run, slowing, help request and shift report so the MES reports can be cut by product.

## How a product is determined

1. The logger reports the program names the machine is running (process tags such as
   `CMA.sSET_VisionProgramWheel7Inspection`).
2. Every raw text a machine reports is listed under **Raw Machine Values**. A manager maps it
   to a normalized **Signature Value** (for example `Raw Black Cones` → Paper: Black).
3. Signature values are linked to **product attribute values**. The machine's dated
   **Configuration History** names the output product template and fixes the attributes the
   machine cannot report (size, box or tray, edition). The engine picks the variant whose
   attribute values match exactly.
4. **Product Rules** are exceptions only; when a rule matches, it wins over the variant match.
5. **Plans and corrections** entered by a manager always win over the machine signature. An
   entry without an end lasts until the next manual entry or the next program change.

A new program combination becomes a product change only after it stays unchanged for the
machine's *Signature Stable For* minutes, so switching programs during a changeover does not
create short runs.

A signature process may be text or a number. A number must be a code, such as a program or
format number: `3` and `3.0` are the same raw value and are mapped like any text. A measured
number such as speed or temperature is not a signature; after 50 unmapped values for one role
on one machine, new values are no longer recorded and the Odoo log warns about it.

## First setup

1. Enable product variants (Inventory → Configuration → Settings → Variants) and create the
   output product template with one attribute line per attribute, each holding all its values.
2. On each machine, **Product Signature** tab:
   - add one line per role, pointing to the machine's process signal;
   - add a Configuration History line dated before the first data, with the output product
     and the fixed attributes.
3. Wait one cron pass (5 minutes). Map everything shown under **Raw Machine Values** with the
   *Not Mapped Yet* filter.
4. Link each Signature Value to its product attribute value.
5. Press **Recompute Product History** on each machine once. It runs in the background.

## Who can do what

| Role          | Can                                                                                         |
|---------------|---------------------------------------------------------------------------------------------|
| Operator      | Read everything; sees the current product in the kiosk header.                             |
| Manager       | Plan and correct products; map raw machine values; read reports.                           |
| Administrator | Signature roles, values, rules, incompatible values, machine signature setup and configuration. |

## Reports (Analytics menu)

- **Stops By Product** — every stop with machine, product, operator and reason. Measures:
  number of stops, total and average duration, stops per run hour. Rates are recomputed for
  every pivot cell from its own totals; run hours use the same conditions without the stop
  reason. A stop belongs to the product and operator at its start.
- **Running By Product** — run time with the same dimensions.
- **OEE By Product** — OEE, availability, performance, downtime and waste losses by machine,
  product, operator, stream, part, shift and day. Computed with the same core functions as
  the kiosk OEE popup, per window of product run × operator session inside each closed
  shift. Stream and part rows show their share of the machine's losses and the OEE points
  they cost.

## Background work

One cron, *MES: Product History From Machine Signatures*, every 5 minutes. Each unit of work
(one machine, one step) is its own short transaction with a 3 second lock timeout, so it
never blocks data intake; a skipped step is retried on the next pass. Open intervals are
marked once they close.

| Step                  | What it does                                                     |
|-----------------------|------------------------------------------------------------------|
| Collect               | Reads new signature values from TimescaleDB into intervals.      |
| Rebuild               | Recomputes runs from the first changed moment.                   |
| Mark                  | Stamps product, operator, machine and shift on closed facts.     |
| Product OEE           | Computes up to 20 closed shifts, 30 minutes after they end.      |

## Troubleshooting

| Symptom                                        | Where to look                                                                 |
|------------------------------------------------|-------------------------------------------------------------------------------|
| Run shows *Unknown signature*                  | *Unrecognized Values* column: map the raw value or add the missing attribute. |
| `no variant …` on a run                        | The variant is archived or excluded, or an attribute sits on several lines.   |
| `no output product in the machine configuration` | Configuration History has no line covering that date.                       |
| A shift is missing from OEE By Product          | *Product OEE Error* field on the shift report; the Odoo log shows `Product OEE failed for …`. |
| Product not updating                           | *Product History Stale From* and *Product Marking Pending From* on the Product Signature tab. |

History starts when the machines first reported signature values. Earlier periods can be
filled with manual plans.
