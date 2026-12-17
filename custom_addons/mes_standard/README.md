# MES Machine Standards

Keeps the standard settings and the standard parts of every machine, the parts installed now with
their serial numbers, and shows what is standard for the product the machine is making.

## What it holds

| Record                 | Menu                                   | What it is                                                         |
|------------------------|----------------------------------------|--------------------------------------------------------------------|
| Standard Setting       | Catalogues → Machine Standards         | One setpoint or value of a machine, optionally only for some products. |
| Machine Component      | Catalogues → Machine Standards         | One position on a machine with its standard P/N and the part installed now. |
| Installed Component    | Catalogues → Machine Standards         | Every part that was or is installed, with S/N and dates.           |
| Setting Parameter      | Catalogues → Machine Standards         | Tank Temperature, Hose Temperature, a vision program…, with default limits. |
| System, Position, Component Type | Catalogues → Machine Standards | Hot Glue, Vision; Tank, Left, Right, Blank, Flap; Hose, Glue Gun… |

## Settings that depend on the product

A setting with nothing under *Applies To* is the same for every product. To make it different for
some products, add another line for the same machine, parameter and position with the product or
its characteristics, for example `Paper: Black`. For the current product the most specific line
wins: a line naming the product beats one that does not, then the line with more characteristics.
When two equally specific lines fit (for example `Paper: Black` and `Format: King Size` on a black
king size product), the first one is shown and marked *several settings fit this product*; add a
line with both characteristics to settle it.

The current product comes from MES Product History. When it is not known, only the settings shared
by every product are shown.

## Limits

A parameter has default limits: none, plus or minus the machine's setpoint, or a fixed range. A
machine setting uses them unless it sets its own. A setpoint outside its own acceptable range is
highlighted, because either the setpoint or the limits are wrong.

## Components

Each machine position has a standard P/N. Its status is *Matches Standard*, *Differs From Standard*,
*Not Verified* (the installed or standard P/N is not known) or *Nothing Installed*. To record a
replacement, add a line with the new part on the position: the part installed before gets the new
part's installation date as its removal date. Technicians can record replacements; only managers
change the standard.

## Where it is shown

- Work centre form, **Standard** tab: the standard for the current product, the settings and the
  components. **Standard By Product** shows the standard for any product the machine makes.
- Kiosk: the **Standard** button next to the machine name opens the same standard read-only, with
  a red count of components that need attention. The button appears only on machines that have a
  standard.

## Import from Excel

Catalogues → Machine Standards → **Import Machine Standards** reads an `.xlsx` file:

| Sheet columns                                                          | Fills                 |
|------------------------------------------------------------------------|-----------------------|
| Title, System, Position Name, Item Name, Item Description, P/N, S/N     | Machine components    |
| Title, System, MetricName, Location, MetricValue, Unit                  | Standard settings     |

*Title* is the machine name in Odoo. `N/A` and empty cells count as unknown. Numbers inside metric
names are dropped (`Hose 1 Temperature` → `Hose Temperature`), the position comes from *Location*.
Running the import again updates what is there; it never records a replacement. With *Installed
P/N Is The Standard* on, the P/N in the file also becomes the position's standard.

## Who can do what

| Role       | Can                                                                   |
|------------|-----------------------------------------------------------------------|
| Operator   | Read everything; see the standard in the kiosk and on the work centre. |
| Technician | Also record installed components and replacements.                    |
| Manager    | Edit settings, components and dictionaries; import from Excel.        |
| Administrator | Also delete dictionary entries.                                   |

## Not in this version

Checks with entered or PLC values, check triggers (shift start, product change, machine power on),
deviation alerts and reports come in the next steps.
