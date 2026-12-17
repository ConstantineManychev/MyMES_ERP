/** @odoo-module **/

import { _t } from "@web/core/l10n/translation";

const SIGNIFICANT_DIGITS = 4;
const COMPACT_FROM = 10000;
const COMPACT_STEPS = [
    [1e9, "G"],
    [1e6, "M"],
    [1e3, "k"],
];
const EMPTY = "—";

function trimmedPrecision(value, digits)
{
    return String(Number(value.toPrecision(digits)));
}

export function formatProcessNumber(value, decimals = "auto")
{
    if (typeof value !== "number" || !Number.isFinite(value))
    {
        return value === null || value === undefined || value === "" ? EMPTY : String(value);
    }
    if (decimals !== "auto")
    {
        const fixed = value.toFixed(Number(decimals));
        return Number(fixed) === 0 ? fixed.replace("-", "") : fixed;
    }
    if (value === 0)
    {
        return "0";
    }
    const magnitude = Math.abs(value);
    if (magnitude >= COMPACT_FROM)
    {
        const [divisor, suffix] = COMPACT_STEPS.find(([step]) => magnitude >= step);
        return trimmedPrecision(value / divisor, SIGNIFICANT_DIGITS) + suffix;
    }
    if (magnitude >= 10 ** SIGNIFICANT_DIGITS / 10)
    {
        return String(Math.round(value));
    }
    return trimmedPrecision(value, SIGNIFICANT_DIGITS);
}

export function formatProcessFull(process)
{
    const value = process?.value;
    if (value === null || value === undefined || value === "")
    {
        return EMPTY;
    }
    if (process.kind === "bool")
    {
        return value ? _t("On") : _t("Off");
    }
    if (typeof value === "number")
    {
        return String(Number(value.toPrecision(12)));
    }
    return String(value);
}

export function formatProcessShort(process)
{
    const value = process?.value;
    if (value === null || value === undefined || value === "")
    {
        return EMPTY;
    }
    if (process.kind === "number" && typeof value === "number")
    {
        return formatProcessNumber(value, process.decimals || "auto");
    }
    return formatProcessFull(process);
}

export function fitCount(widths, available, gap, moreWidth)
{
    const total = widths.reduce((sum, width, index) => sum + width + (index ? gap : 0), 0);
    if (total <= available)
    {
        return widths.length;
    }
    let used = moreWidth;
    let count = 0;
    for (const width of widths)
    {
        const next = used + gap + width;
        if (next > available)
        {
            break;
        }
        used = next;
        count += 1;
    }
    return count;
}
