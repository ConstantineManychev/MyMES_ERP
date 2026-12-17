/** @odoo-module **/

import { Component, onMounted, onPatched, onWillUnmount, onWillUpdateProps, reactive, useRef, useState } from "@odoo/owl";
import { usePopover } from "@web/core/popover/popover_hook";
import { _t } from "@web/core/l10n/translation";
import { fitCount, formatProcessFull, formatProcessShort } from "./board_process_format";

function processTitle(process)
{
    const value = formatProcessFull(process);
    const parts = [`${process.name}: ${value}${process.unit && value !== "—" ? " " + process.unit : ""}`];
    if (process.at)
    {
        parts.push(_t("Updated %s", process.at));
    }
    if (process.stale)
    {
        parts.push(_t("No fresh value from the machine"));
    }
    return parts.join("\n");
}

function chipClass(process)
{
    return {
        o_mes_board_proc_stale: Boolean(process.stale),
        o_mes_board_proc_missing: Boolean(process.missing),
        o_mes_board_proc_bool: process.kind === "bool",
    };
}

export class MesBoardProcessList extends Component
{
    static template = "mes_core.BoardProcessList";
    static props = ["*"];

    setup()
    {
        this.list = useState(this.props.list);
    }

    fullValue(process)
    {
        return formatProcessFull(process);
    }

    chipClass(process)
    {
        return chipClass(process);
    }

    processTitle(process)
    {
        return processTitle(process);
    }
}

export class MesBoardProcessStrip extends Component
{
    static template = "mes_core.BoardProcessStrip";
    static props = ["*"];

    setup()
    {
        this.stripRef = useRef("strip");
        this.measureRef = useRef("measure");
        this.state = useState({ shown: (this.props.processes || []).length });
        this.list = reactive({ title: this.props.title || "", processes: this.props.processes || [] });
        this.popover = usePopover(MesBoardProcessList, { position: "bottom-end" });
        this.observer = null;

        onMounted(() =>
        {
            this.measure();
            if (window.ResizeObserver && this.stripRef.el)
            {
                this.observer = new ResizeObserver(() => this.measure());
                this.observer.observe(this.stripRef.el);
            }
        });

        onPatched(() => this.measure());

        onWillUpdateProps((nextProps) =>
        {
            this.list.title = nextProps.title || "";
            this.list.processes = nextProps.processes || [];
        });

        onWillUnmount(() => this.observer?.disconnect());
    }

    get processes()
    {
        return this.props.processes || [];
    }

    get visibleProcesses()
    {
        return this.processes.slice(0, this.state.shown);
    }

    get hiddenCount()
    {
        return Math.max(0, this.processes.length - this.state.shown);
    }

    get moreTitle()
    {
        return _t("%s more: show all values", this.hiddenCount);
    }

    measure()
    {
        const strip = this.stripRef.el;
        const measure = this.measureRef.el;
        if (!strip || !measure)
        {
            return;
        }
        const chips = [...measure.querySelectorAll(":scope > .o_mes_board_proc_chip")];
        const more = measure.querySelector(":scope > .o_mes_board_proc_more");
        const gap = parseFloat(window.getComputedStyle(strip).columnGap) || 0;
        const widths = chips.map((chip) => Math.ceil(chip.getBoundingClientRect().width));
        const moreWidth = more ? Math.ceil(more.getBoundingClientRect().width) : 0;
        const shown = fitCount(widths, Math.floor(strip.clientWidth), gap, moreWidth);
        if (shown !== this.state.shown)
        {
            this.state.shown = shown;
        }
    }

    shortValue(process)
    {
        return formatProcessShort(process);
    }

    chipClass(process)
    {
        return chipClass(process);
    }

    processTitle(process)
    {
        return processTitle(process);
    }

    openList(ev)
    {
        if (this.popover.isOpen)
        {
            this.popover.close();
            return;
        }
        this.popover.open(ev.currentTarget, { list: this.list });
    }
}
