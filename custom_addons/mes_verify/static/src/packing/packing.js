/** @odoo-module **/

import { Component, onMounted, onWillStart, onWillUnmount, useRef, useState } from "@odoo/owl";
import { loadJS } from "@web/core/assets";
import { _t } from "@web/core/l10n/translation";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { patch } from "@web/core/utils/patch";
import { KioskAction } from "@mes_core/js/kiosk/kiosk_action";
import { KioskCharts } from "@mes_core/js/kiosk/kiosk_charts";
import { meshRpc } from "@mes_core/js/kiosk/mesh_rpc";
import { MesSupervisorBoard } from "@mes_core/js/supervisor_board";

const WORKCENTER_MODEL = "mrp.workcenter";
const TREND_REFRESH_MS = 120000;
const SERIES_COLORS = {
    total: "#ef4444",
    critical: "#dc2626",
    major: "#f59e0b",
    minor: "#3b82f6",
    other: "#f472b6",
    none: "#94a3b8",
};
const DEFECT_COLOR = "#a855f7";
const PACKER_TOTAL_COLOR = "#c084fc";
const PACKED_COLOR = "#e9d5ff";
const FLOATING_BAR_TOOLTIP = {
    callbacks: {
        label: (item) => Array.isArray(item.raw?.y)
            ? `${item.dataset.label}: ${Math.round(item.raw.y[1] - item.raw.y[0]).toLocaleString()}`
            : `${item.dataset.label}: ${item.formattedValue}`,
    },
};
const KIOSK_AXIS_COLOR = "#94a3b8";
const PACKING_AXIS_HEADROOM = 2.5;

function errorText(error)
{
    return (error && (error.data?.message || error.message)) || _t("The data could not be loaded.");
}

function formatNumber(value)
{
    return Math.round(value || 0).toLocaleString();
}

function formatPercent(value)
{
    return `${(Math.round((value || 0) * 10) / 10).toLocaleString()}%`;
}

function shareOfWaste(value, data)
{
    const waste = data?.waste || 0;
    return waste > 0 ? formatPercent((value / waste) * 100) : "";
}

const breakdownFormatters = {
    packingNumber(value)
    {
        return formatNumber(value);
    },

    packingPercent(value)
    {
        return formatPercent(value);
    },

    packingShare(value, data)
    {
        return shareOfWaste(value, data);
    },
};

export class PackingWastePopup extends Component
{
    static template = "mes_verify.PackingWastePopup";
    static props = ["*"];

    setup()
    {
        this.orm = useService("orm");
        this.state = useState({ loading: true, error: false, data: null });
        onWillStart(() => this.load());
    }

    get workcenterId()
    {
        const params = (this.props.action && this.props.action.params) || {};
        return params.workcenter_id;
    }

    async load()
    {
        this.state.loading = true;
        this.state.error = false;
        try
        {
            const result = await this.orm.call(WORKCENTER_MODEL, "get_packing_breakdown", [[this.workcenterId]]);
            if (result.ok)
            {
                this.state.data = result;
            }
            else
            {
                this.state.error = result.error;
            }
        }
        catch (error)
        {
            this.state.error = errorText(error);
        }
        finally
        {
            this.state.loading = false;
        }
    }

    formatNumber(value)
    {
        return formatNumber(value);
    }

    formatPercent(value)
    {
        return formatPercent(value);
    }

    share(value)
    {
        return shareOfWaste(value, this.state.data);
    }
}

Object.assign(PackingWastePopup.prototype, breakdownFormatters);

export class PackingDefectTrend extends Component
{
    static template = "mes_verify.PackingDefectTrend";
    static props = {
        workcenterId: Number,
        kiosk: { type: Boolean, optional: true },
    };

    setup()
    {
        this.orm = useService("orm");
        this.canvasRef = useRef("canvas");
        this.chart = null;
        this.state = useState({
            loading: true,
            error: false,
            range: "shift",
            mode: "total",
            defect: "",
            data: null,
        });
        onMounted(async () =>
        {
            await loadJS("/web/static/lib/Chart/Chart.js");
            await this.load();
            this.timer = setInterval(() => this.load(), TREND_REFRESH_MS);
        });
        onWillUnmount(() =>
        {
            clearInterval(this.timer);
            this.destroyChart();
        });
    }

    async fetch()
    {
        const args = { range_key: this.state.range, mode: this.state.mode, defect_key: this.state.defect };
        if (this.props.kiosk)
        {
            return meshRpc("/mes/verify/packing_trend", { workcenter_id: this.props.workcenterId, ...args });
        }
        return this.orm.call(WORKCENTER_MODEL, "get_packing_trend", [[this.props.workcenterId]], args);
    }

    async load()
    {
        try
        {
            const result = await this.fetch();
            this.state.data = result;
            this.state.defect = result.defect || "";
            this.state.error = false;
        }
        catch (error)
        {
            this.state.error = errorText(error);
        }
        finally
        {
            this.state.loading = false;
        }
        requestAnimationFrame(() => this.draw());
    }

    async setRange(range)
    {
        this.state.range = range;
        await this.load();
    }

    async setMode(mode)
    {
        this.state.mode = mode;
        if (mode !== "defect")
        {
            this.state.defect = "";
        }
        await this.load();
    }

    async setDefect(ev)
    {
        this.state.defect = ev.target.value;
        await this.load();
    }

    destroyChart()
    {
        if (this.chart)
        {
            this.chart.destroy();
            this.chart = null;
        }
    }

    draw()
    {
        const data = this.state.data;
        if (!this.canvasRef.el || !window.Chart || !data || !data.ok)
        {
            return;
        }
        this.destroyChart();
        const textColor = this.props.kiosk ? "#e2e8f0" : "#495057";
        const gridColor = this.props.kiosk ? "rgba(148,163,184,0.15)" : "rgba(0,0,0,0.06)";
        const datasets = data.series.map((series) => ({
            label: series.name,
            data: series.data,
            backgroundColor: data.mode === "defect" ? DEFECT_COLOR : (SERIES_COLORS[series.key] || SERIES_COLORS.none),
            borderWidth: 0,
            stack: "rejected",
        }));
        this.chart = new window.Chart(this.canvasRef.el, {
            type: "bar",
            data: { labels: data.labels, datasets },
            options: {
                responsive: true,
                maintainAspectRatio: false,
                animation: false,
                scales: {
                    x: { stacked: true, ticks: { color: textColor }, grid: { color: gridColor } },
                    y: { stacked: true, beginAtZero: true, ticks: { color: textColor, precision: 0 }, grid: { color: gridColor } },
                },
                plugins: {
                    legend: { display: datasets.length > 1, labels: { color: textColor } },
                },
            },
        });
    }

    formatNumber(value)
    {
        return formatNumber(value);
    }
}

export class PackingDefectTrendWidget extends Component
{
    static template = "mes_verify.PackingDefectTrendWidget";
    static components = { PackingDefectTrend };
    static props = ["*"];
}

registry.category("actions").add("mes_verify.packing_waste_popup", PackingWastePopup);
registry.category("view_widgets").add("packing_defect_trend", { component: PackingDefectTrendWidget });

patch(KioskAction.prototype, {
    ...breakdownFormatters,

    setup()
    {
        super.setup(...arguments);
        Object.assign(this.state, {
            packingModal: false,
            packingLoading: false,
            packingError: false,
            packingBreakdown: null,
        });
    },

    get verifyShown()
    {
        return Boolean(this.state.data?.workcenter?.verify_linked);
    },

    async openPackingModal()
    {
        Object.assign(this.state, {
            packingModal: true,
            packingLoading: true,
            packingError: false,
            packingBreakdown: null,
        });
        try
        {
            const result = await meshRpc("/mes/verify/packing_breakdown", { workcenter_id: this.state.workcenterId });
            if (result.ok)
            {
                this.state.packingBreakdown = result;
            }
            else
            {
                this.state.packingError = result.error || _t("The data could not be loaded.");
            }
        }
        catch (error)
        {
            this.state.packingError = errorText(error);
        }
        finally
        {
            this.state.packingLoading = false;
        }
    },

    closePackingModal()
    {
        this.state.packingModal = false;
        this.state.packingBreakdown = null;
        this.state.packingError = false;
    },

    async openCompareModal()
    {
        await super.openCompareModal(...arguments);
        if (!this.verifyShown)
        {
            return;
        }
        this.state.compareLoading = true;
        try
        {
            const result = await meshRpc("/mes/kiosk/shift_comparison", {
                workcenter_id: this.state.workcenterId,
                kind: "packing",
            });
            this.state.compareData = { ...this.state.compareData, packing: result.ok ? result : { rows: [] } };
        }
        catch (error)
        {
            this.state.compareData = { ...this.state.compareData, packing: { rows: [] } };
        }
        finally
        {
            this.state.compareLoading = false;
        }
    },

    get comparePackingRows()
    {
        return this._applyCompareSort((this.state.compareData.packing?.rows || []).slice());
    },
});

patch(KioskCharts.prototype, {
    setup()
    {
        super.setup(...arguments);
        Object.assign(this.state, {
            packing: null,
            packingMode: "total",
            packingDefect: "",
            packingShowPacked: true,
            packingOwnAxis: false,
        });
    },

    async fetchData()
    {
        await super.fetchData(...arguments);
        const packing = this.rawMetric?.packing || null;
        this.state.packing = packing;
        const defects = packing?.defects || [];
        if (this.state.packingDefect && !defects.some((defect) => defect.key === this.state.packingDefect))
        {
            this.state.packingDefect = defects.length ? defects[0].key : "";
        }
    },

    get packingDefects()
    {
        return this.state.packing?.defects || [];
    },

    get packingDefectLabel()
    {
        const defect = this.packingDefects.find((entry) => entry.key === this.state.packingDefect);
        return defect ? defect.name : "";
    },

    setPackingMode(mode)
    {
        this.state.packingMode = this.state.packingMode === mode ? "none" : mode;
        if (this.state.packingMode === "defect" && !this.state.packingDefect && this.packingDefects.length)
        {
            this.state.packingDefect = this.packingDefects[0].key;
        }
        this.state.renderTick += 1;
    },

    setPackingDefect(ev)
    {
        this.state.packingDefect = ev.target.value;
        this.state.renderTick += 1;
    },

    togglePacked()
    {
        this.state.packingShowPacked = !this.state.packingShowPacked;
        this.state.renderTick += 1;
    },

    toggleOwnAxis(ev)
    {
        this.state.packingOwnAxis = Boolean(ev.target.checked);
        this.state.renderTick += 1;
    },

    packingSeries()
    {
        const packing = this.state.packing;
        if (!packing)
        {
            return [];
        }
        if (this.state.packingMode === "group")
        {
            return packing.groups.map((group) => ({
                label: `${_t("Packer")}: ${group.name}`,
                data: group.data,
                color: SERIES_COLORS[group.key] || SERIES_COLORS.none,
            }));
        }
        if (this.state.packingMode === "defect")
        {
            const defect = this.packingDefects.find((entry) => entry.key === this.state.packingDefect)
                || this.packingDefects[0];
            return defect ? [{ label: `${_t("Packer")}: ${defect.name}`, data: defect.data, color: DEFECT_COLOR }] : [];
        }
        if (this.state.packingMode === "total" && packing.rejected)
        {
            return [{ label: _t("Packer rejected"), data: packing.total, color: PACKER_TOTAL_COLOR }];
        }
        return [];
    },

    renderChart()
    {
        super.renderChart(...arguments);
        this.addPackingSeries();
    },

    addPackingSeries()
    {
        const chart = this.chartInst;
        const packing = this.state.packing;
        if (!chart || !packing || typeof window.Chart?.defaults?.plugins === "undefined")
        {
            return;
        }
        const stepSec = this.rawMetric?.chart?.bucket_sec || 900;
        const perHour = this.state.chartMode === "rate";
        const scaled = (value) => perHour ? Math.round(((Number(value) || 0) * 3600) / stepSec) : Number(value) || 0;
        let added = false;
        if (this.state.packingShowPacked && packing.packed_total)
        {
            chart.data.datasets.push({
                type: "line",
                label: perHour ? _t("Packed (Units/h)") : _t("Packed (Total)"),
                data: packing.packed.map((value, index) => ({ x: index * stepSec, y: scaled(value) })),
                xAxisID: "x",
                yAxisID: "yCount",
                borderColor: PACKED_COLOR,
                backgroundColor: "transparent",
                borderWidth: 2,
                fill: false,
                tension: 0.3,
                pointRadius: 2,
            });
            added = true;
        }
        const series = this.packingSeries();
        if (series.length)
        {
            const axis = this.state.packingOwnAxis ? "yPacking" : "yCount";
            const base = [];
            for (const entry of series)
            {
                const data = entry.data.slice(1).map((value, index) =>
                {
                    const low = base[index] || 0;
                    const amount = scaled(value);
                    base[index] = low + amount;
                    return { x: (index + 0.5) * stepSec, y: amount ? [low, low + amount] : null };
                });
                chart.data.datasets.push({
                    type: "bar",
                    label: entry.label,
                    data,
                    xAxisID: "x",
                    yAxisID: axis,
                    backgroundColor: `${entry.color}59`,
                    borderColor: entry.color,
                    borderWidth: 1,
                    barPercentage: 0.7,
                    categoryPercentage: 0.8,
                    grouped: false,
                    order: 10,
                    tooltip: FLOATING_BAR_TOOLTIP,
                });
            }
            if (this.state.packingOwnAxis)
            {
                chart.options.scales.yPacking = {
                    type: "linear",
                    position: "right",
                    beginAtZero: true,
                    suggestedMax: Math.max(1, Math.ceil(Math.max(0, ...base) * PACKING_AXIS_HEADROOM)),
                    grid: { drawOnChartArea: false },
                    ticks: { color: KIOSK_AXIS_COLOR, precision: 0 },
                    title: {
                        display: true,
                        text: perHour ? _t("Packer rejected/h") : _t("Packer rejected"),
                        color: KIOSK_AXIS_COLOR,
                    },
                };
            }
            added = true;
        }
        if (added)
        {
            chart.update("none");
        }
    },
});

patch(MesSupervisorBoard.prototype, {
    async openPacking(machine)
    {
        await this.actionService.doActionButton({
            type: "object",
            name: "action_open_packing_waste",
            resModel: WORKCENTER_MODEL,
            resId: machine.id,
            context: {},
        });
    },

    packedOeeClass(machine)
    {
        return this.oeeClass({ oee: machine.packed_oee });
    },

    get verifyColumns()
    {
        return (this.state.machines || []).some((machine) => machine.verify_linked);
    },
});
