/** @odoo-module **/

import { Component, onWillStart, useState } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { _t } from "@web/core/l10n/translation";

const WORKCENTER_MODEL = "mrp.workcenter";

function toggleTitleOf(row)
{
    return row.open ? _t("Hide related counts") : _t("Show related counts");
}

function commentToggleTitleOf(row)
{
    return row.open ? _t("Hide comments") : _t("Show comments");
}

function countIdOf(item)
{
    return item.count_id || false;
}

function relatedIdsOf(item)
{
    const id = countIdOf(item);
    return (item.related_ids || []).filter((relatedId) => relatedId && relatedId !== id);
}

export function relatedRows(visible, { lookup, expanded = {}, sort = (list) => list })
{
    const visibleById = new Map();
    for (const item of visible)
    {
        const id = countIdOf(item);
        if (id)
        {
            visibleById.set(id, item);
        }
    }
    const nested = new Set();
    for (const item of visible)
    {
        const id = countIdOf(item);
        for (const childId of relatedIdsOf(item))
        {
            const child = visibleById.get(childId);
            if (child && !relatedIdsOf(child).includes(id))
            {
                nested.add(childId);
            }
        }
    }
    const roots = visible.filter((item) => !nested.has(countIdOf(item)));
    const reached = new Set();
    const walk = (item) =>
    {
        const id = countIdOf(item);
        if (!id || reached.has(id))
        {
            return;
        }
        reached.add(id);
        for (const childId of relatedIdsOf(item))
        {
            const child = lookup(childId);
            if (child)
            {
                walk(child);
            }
        }
    };
    roots.forEach(walk);
    for (const item of visible)
    {
        const id = countIdOf(item);
        if (id && !reached.has(id))
        {
            roots.push(item);
            walk(item);
        }
    }
    const rows = [];
    const emit = (item, depth, parentKey, trail) =>
    {
        const id = countIdOf(item);
        const key = `${parentKey}/${id || item.name}`;
        const children = id
            ? sort(relatedIdsOf(item).filter((childId) => !trail.has(childId)).map(lookup).filter(Boolean))
            : [];
        const open = Boolean(expanded[key]);
        rows.push({ key, item, depth, open, childCount: children.length });
        if (open && children.length)
        {
            const nextTrail = new Set(trail);
            nextTrail.add(id);
            children.forEach((child) => emit(child, depth + 1, key, nextTrail));
        }
    };
    sort(roots).forEach((item) => emit(item, 0, "", new Set()));
    return rows;
}

export function downtimeRows(items, { expanded = {}, sort = (list) => list })
{
    const rows = [];
    for (const item of sort(items))
    {
        const comments = item.comments || [];
        const key = `event/${item.name}`;
        const open = Boolean(expanded[key]);
        rows.push({ key, item, depth: 0, open, childCount: comments.length });
        if (open)
        {
            for (const comment of sort(comments))
            {
                const kind = comment.no_comment ? "none" : "text";
                rows.push({ key: `${key}/${kind}/${comment.name}`, item: comment, depth: 1, open: false, childCount: 0 });
            }
        }
    }
    return rows;
}

export function downtimeTotals(items)
{
    const totals = { frequency: 0, freq_per_hour: 0, duration_min: 0, duration_per_hour: 0 };
    for (const item of items)
    {
        for (const field of Object.keys(totals))
        {
            totals[field] += item[field] || 0;
        }
    }
    totals.avg_duration_per_stop = totals.frequency ? totals.duration_min / totals.frequency : 0;
    return totals;
}

export function wheelTabsOf(items)
{
    const wheels = new Set();
    for (const item of items)
    {
        if (item.wheel)
        {
            wheels.add(item.wheel);
        }
    }
    return [...wheels].sort((a, b) => a - b);
}

export function wheelTotalsOf(items)
{
    const totals = {};
    for (const item of items)
    {
        if (item.wheel && !item.module)
        {
            totals[item.wheel] = (totals[item.wheel] || 0) + (item.total || 0);
        }
    }
    for (const wheel of wheelTabsOf(items))
    {
        if (totals[wheel] === undefined)
        {
            totals[wheel] = items
                .filter((item) => item.wheel === wheel && item.module)
                .reduce((sum, item) => sum + (item.total || 0), 0);
        }
    }
    return totals;
}

export function filterWheelTab(items, tab)
{
    if (tab === "no_wheel")
    {
        return items.filter((item) => !item.wheel);
    }
    if (tab && tab !== "all")
    {
        const wheel = parseInt(tab.replace("wheel_", ""), 10);
        return items.filter((item) => item.wheel === wheel && item.module);
    }
    return items;
}

export function sortedBy(items, field, direction, valueOf = (item, name) => item[name])
{
    const factor = direction === "asc" ? 1 : -1;
    return items.slice().sort((a, b) =>
    {
        const first = valueOf(a, field);
        const second = valueOf(b, field);
        if (typeof first === "string" || typeof second === "string")
        {
            return String(first || "").localeCompare(String(second || "")) * factor;
        }
        return ((first || 0) - (second || 0)) * factor;
    });
}

export function placeholderLookup(items, related, makePlaceholder)
{
    const byId = new Map(items.filter(countIdOf).map((item) => [countIdOf(item), item]));
    const cache = new Map();
    return (id) =>
    {
        if (byId.has(id))
        {
            return byId.get(id);
        }
        const info = related && related[id];
        if (!info)
        {
            return null;
        }
        if (!cache.has(id))
        {
            cache.set(id, makePlaceholder(info));
        }
        return cache.get(id);
    };
}

const VARIANT_CLASSES = {
    kiosk: {
        tabs: "o_mes_kiosk_loss_tabs",
        body: "o_mes_kiosk_loss_body",
        table: "o_mes_kiosk_loss_table table table-sm",
    },
    backend: {
        tabs: "o_mes_lb_tabs",
        body: "o_mes_lb_body",
        table: "o_mes_lb_table table table-sm table-hover",
    },
};

export class WasteLossTable extends Component
{
    static template = "mes_core.WasteLossTable";
    static props = {
        items: Array,
        related: { type: Object, optional: true },
        variant: { type: String, optional: true },
        onSelect: { type: Function, optional: true },
    };

    setup()
    {
        this.state = useState({ tab: "all", sortField: "total", sortDir: "desc", expanded: {} });
    }

    get classes()
    {
        return VARIANT_CLASSES[this.props.variant] || VARIANT_CLASSES.backend;
    }

    get wheelTabs()
    {
        return wheelTabsOf(this.props.items);
    }

    get wheelTotals()
    {
        return wheelTotalsOf(this.props.items);
    }

    get rows()
    {
        const sort = (list) => sortedBy(list, this.state.sortField, this.state.sortDir);
        const lookup = placeholderLookup(this.props.items, this.props.related, (info) => ({
            ...info,
            total: 0,
            per_hour: 0,
            placeholder: true,
        }));
        return relatedRows(filterWheelTab(this.props.items, this.state.tab), {
            lookup,
            expanded: this.state.expanded,
            sort,
        });
    }

    selectTab(tab)
    {
        this.state.tab = tab;
    }

    sortBy(field)
    {
        if (this.state.sortField === field)
        {
            this.state.sortDir = this.state.sortDir === "asc" ? "desc" : "asc";
            return;
        }
        this.state.sortField = field;
        this.state.sortDir = field === "name" ? "asc" : "desc";
    }

    sortMark(field)
    {
        if (this.state.sortField !== field)
        {
            return "";
        }
        return this.state.sortDir === "asc" ? "▲" : "▼";
    }

    toggle(row)
    {
        this.state.expanded[row.key] = !this.state.expanded[row.key];
    }

    toggleTitle(row)
    {
        return toggleTitleOf(row);
    }

    select(row)
    {
        if (this.props.onSelect && row.item.count_id)
        {
            this.props.onSelect(row.item.count_id);
        }
    }

    indent(row)
    {
        return `padding-left: ${row.depth * 1.5}rem;`;
    }

    formatTotal(value)
    {
        return Math.round(value || 0);
    }

    formatRate(value)
    {
        return (value || 0).toFixed(1);
    }
}

export class DowntimeLossTable extends Component
{
    static template = "mes_core.DowntimeLossTable";
    static props = {
        items: Array,
        variant: { type: String, optional: true },
    };

    setup()
    {
        this.state = useState({ sortField: "duration_min", sortDir: "desc", expanded: {} });
    }

    get classes()
    {
        return VARIANT_CLASSES[this.props.variant] || VARIANT_CLASSES.backend;
    }

    get rows()
    {
        const sort = (list) => sortedBy(list, this.state.sortField, this.state.sortDir);
        return downtimeRows(this.props.items, { expanded: this.state.expanded, sort });
    }

    get totals()
    {
        return downtimeTotals(this.props.items);
    }

    sortBy(field)
    {
        if (this.state.sortField === field)
        {
            this.state.sortDir = this.state.sortDir === "asc" ? "desc" : "asc";
            return;
        }
        this.state.sortField = field;
        this.state.sortDir = field === "name" ? "asc" : "desc";
    }

    sortMark(field)
    {
        if (this.state.sortField !== field)
        {
            return "";
        }
        return this.state.sortDir === "asc" ? "▲" : "▼";
    }

    toggle(row)
    {
        this.state.expanded[row.key] = !this.state.expanded[row.key];
    }

    toggleTitle(row)
    {
        return commentToggleTitleOf(row);
    }

    indent(row)
    {
        return `padding-left: ${row.depth * 1.5}rem;`;
    }

    fixed(value, digits)
    {
        return (value || 0).toFixed(digits);
    }
}

export class OeeDetailTable extends Component
{
    static template = "mes_core.OeeDetailTable";
    static props = {
        items: Array,
        tableClass: { type: String, optional: true },
    };

    setup()
    {
        this.state = useState({ expanded: {} });
    }

    get rows()
    {
        const counts = this.props.items.filter((item) => item.kind === "count");
        const events = this.props.items.filter((item) => item.kind !== "count");
        const sort = (list) => list.slice().sort((a, b) => (b.pct || 0) - (a.pct || 0)
            || String(a.name || "").localeCompare(String(b.name || "")));
        const lookup = placeholderLookup(counts, null, () => null);
        const countRows = relatedRows(counts, { lookup, expanded: this.state.expanded, sort });
        const eventRows = events.map((item, index) => ({
            key: `event/${index}/${item.name}`,
            item,
            depth: 0,
            open: false,
            childCount: 0,
        }));
        return [...countRows, ...eventRows];
    }

    toggle(row)
    {
        this.state.expanded[row.key] = !this.state.expanded[row.key];
    }

    toggleTitle(row)
    {
        return toggleTitleOf(row);
    }

    indent(row)
    {
        return `padding-left: ${row.depth * 1.5}rem;`;
    }
}

export class OeeBreakdownTree extends Component
{
    static template = "mes_core.OeeBreakdownTree";
    static props = {
        data: Object,
        onDetail: Function,
    };

    setup()
    {
        this.state = useState({ open: [] });
    }

    isOpen(key)
    {
        return this.state.open.includes(key);
    }

    toggle(key)
    {
        this.state.open = this.isOpen(key)
            ? this.state.open.filter((openKey) => openKey !== key)
            : [...this.state.open, key];
    }

    detail(node, kind, ev)
    {
        if (ev && ev.stopPropagation)
        {
            ev.stopPropagation();
        }
        const labels = {
            machine: _t("Machine"),
            stream: _t("Stream"),
            part: _t("Part"),
            piece: _t("Piece"),
        };
        this.props.onDetail(node, labels[kind] || kind, ev);
    }
}

function popupWorkcenterId(props)
{
    const params = (props.action && props.action.params) || {};
    return params.workcenter_id || false;
}

function rpcErrorText(error)
{
    return (error && error.data && error.data.message) || (error && error.message) || String(error);
}

export class WasteLossesPopup extends Component
{
    static template = "mes_core.WasteLossesPopup";
    static components = { WasteLossTable };
    static props = ["*"];

    setup()
    {
        this.orm = useService("orm");
        this.state = useState({ loading: true, error: false, items: [], related: {} });
        onWillStart(() => this.load());
    }

    async load()
    {
        this.state.loading = true;
        this.state.error = false;
        try
        {
            const result = await this.orm.call(WORKCENTER_MODEL, "get_waste_breakdown", [[popupWorkcenterId(this.props)]]);
            if (result.ok)
            {
                this.state.items = result.items || [];
                this.state.related = result.related || {};
            }
            else
            {
                this.state.error = result.error || _t("No data for current shift.");
            }
        }
        catch (error)
        {
            this.state.error = rpcErrorText(error);
        }
        finally
        {
            this.state.loading = false;
        }
    }
}

export class DowntimeLossesPopup extends Component
{
    static template = "mes_core.DowntimeLossesPopup";
    static components = { DowntimeLossTable };
    static props = ["*"];

    setup()
    {
        this.orm = useService("orm");
        this.state = useState({ loading: true, error: false, items: [] });
        onWillStart(() => this.load());
    }

    async load()
    {
        this.state.loading = true;
        this.state.error = false;
        try
        {
            const result = await this.orm.call(WORKCENTER_MODEL, "get_downtime_breakdown", [[popupWorkcenterId(this.props)]]);
            if (result.ok)
            {
                this.state.items = result.items || [];
            }
            else
            {
                this.state.error = result.error || _t("No data for current shift.");
            }
        }
        catch (error)
        {
            this.state.error = rpcErrorText(error);
        }
        finally
        {
            this.state.loading = false;
        }
    }
}

export class OeeBreakdownPopup extends Component
{
    static template = "mes_core.OeeBreakdownPopup";
    static components = { OeeBreakdownTree, OeeDetailTable };
    static props = ["*"];

    setup()
    {
        this.orm = useService("orm");
        this.state = useState({ loading: true, error: false, data: null, detail: null });
        onWillStart(() => this.load());
    }

    async load()
    {
        this.state.loading = true;
        this.state.error = false;
        this.state.detail = null;
        try
        {
            const result = await this.orm.call(WORKCENTER_MODEL, "get_oee_breakdown", [[popupWorkcenterId(this.props)]]);
            if (result.ok)
            {
                this.state.data = result;
            }
            else
            {
                this.state.error = result.error || _t("No data for current shift.");
            }
        }
        catch (error)
        {
            this.state.error = rpcErrorText(error);
        }
        finally
        {
            this.state.loading = false;
        }
    }

    get runtimeText()
    {
        const machine = this.state.data.machine;
        return _t("Runtime %(runtime)s h of %(planned)s h planned", {
            runtime: machine.runtime_hours,
            planned: machine.planned_hours,
        });
    }

    openDetail(node, kind)
    {
        this.state.detail = { title: `${kind}: ${node.name}`, items: node.items || [] };
    }

    closeDetail()
    {
        this.state.detail = null;
    }
}

registry.category("actions").add("mes_core.waste_losses_popup", WasteLossesPopup);
registry.category("actions").add("mes_core.oee_breakdown_popup", OeeBreakdownPopup);
registry.category("actions").add("mes_core.downtime_losses_popup", DowntimeLossesPopup);
