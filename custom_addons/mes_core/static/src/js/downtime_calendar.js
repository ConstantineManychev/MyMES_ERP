/** @odoo-module **/

import { Component, onWillStart, useState } from "@odoo/owl";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { _t } from "@web/core/l10n/translation";
import { Dialog } from "@web/core/dialog/dialog";

const { DateTime, Info } = luxon;

const MODEL = "mes.downtime.calendar";
const LOCAL_FORMAT = "yyyy-MM-dd HH:mm";
const DAY_FORMAT = "yyyy-MM-dd";
const ZOOM_STORAGE_KEY = "mes_downtime_calendar_zoom";
const KINDS = ["weekly", "one_time"];
const ZOOMS = ["week", "weeks", "months"];
const PM_ORIGINS = ["kiosk", "workcenter", "dashboard"];
const VISIBLE_MACHINES = 2;
const CHIP_LIMIT = 6;
const EVENT_LIMIT = 8;
const SEARCH_DELAY_MS = 250;
const DAY_MINUTES = 1440;
const WEEK_MINUTES = 7 * DAY_MINUTES;

export function parseLocal(text)
{
    return text ? DateTime.fromFormat(text, LOCAL_FORMAT, { zone: "utc" }) : null;
}

export function parseDay(text)
{
    return DateTime.fromFormat(text, DAY_FORMAT, { zone: "utc" });
}

export function toInput(text)
{
    return text ? text.replace(" ", "T") : "";
}

export function fromInput(value)
{
    return value ? value.replace("T", " ").slice(0, 16) : false;
}

export function nowLocal(tz)
{
    const now = DateTime.now().setZone(tz || "utc");
    return (now.isValid ? now : DateTime.utc()).toFormat(LOCAL_FORMAT);
}

export function clockText(minutes)
{
    const hours = Math.floor(minutes / 60);
    return `${String(hours).padStart(2, "0")}:${String(minutes % 60).padStart(2, "0")}`;
}

export function clockMinutes(text)
{
    const [hours, minutes] = (text || "0:0").split(":").map((part) => parseInt(part, 10) || 0);
    return hours * 60 + minutes;
}

export function formatHours(hours)
{
    const value = Number(hours) || 0;
    const rounded = value >= 10 ? Math.round(value) : Math.round(value * 10) / 10;
    return _t("%s h", rounded);
}

export function chainMinutes(chain)
{
    const start = chain.from_day * DAY_MINUTES + clockMinutes(chain.from_time);
    const end = chain.to_day * DAY_MINUTES + clockMinutes(chain.to_time);
    return ((end - start) % WEEK_MINUTES + WEEK_MINUTES) % WEEK_MINUTES || WEEK_MINUTES;
}

export function chainLabel(chain, weekdays)
{
    const minutes = chain.minutes ?? chainMinutes(chain);
    const fromMinute = chain.from_minute ?? clockMinutes(chain.from_time);
    const toMinute = chain.to_minute ?? clockMinutes(chain.to_time);
    const from = `${weekdays[chain.from_day]} ${clockText(fromMinute)}`;
    if (minutes >= WEEK_MINUTES)
    {
        return _t("All week from %s", from);
    }
    if (chain.to_day === chain.from_day && toMinute > fromMinute)
    {
        return `${from}–${clockText(toMinute)}`;
    }
    if (toMinute === 0 && chain.to_day === (chain.from_day + 1) % 7)
    {
        return `${from}–24:00`;
    }
    return `${from} → ${weekdays[chain.to_day]} ${clockText(toMinute)}`;
}

export function formatWhen(text)
{
    const moment = parseLocal(fromInput(text));
    return moment && moment.isValid ? moment.toFormat("ccc d LLL yyyy HH:mm") : "";
}

export function worksText(rule)
{
    const from = formatWhen(rule.active_from);
    const until = formatWhen(rule.active_until);
    if (from && until)
    {
        return _t("Works from %(from)s until %(until)s", { from, until });
    }
    if (from)
    {
        return _t("Works from %s with no end", from);
    }
    if (until)
    {
        return _t("Works until %s", until);
    }
    return _t("Works with no end");
}

export function nextVersionText(successor)
{
    return _t("Next version from %s", formatWhen(successor.active_from));
}

export function errorMessage(error)
{
    return (error && error.data && error.data.message) || (error && error.message) || String(error);
}

function readStoredZoom()
{
    try
    {
        const stored = window.localStorage.getItem(ZOOM_STORAGE_KEY);
        return ZOOMS.includes(stored) ? stored : "week";
    }
    catch (error)
    {
        return "week";
    }
}

function storeZoom(zoom)
{
    try
    {
        window.localStorage.setItem(ZOOM_STORAGE_KEY, zoom);
    }
    catch (error)
    {
        return;
    }
}

function kindLabel(kind)
{
    return kind === "weekly" ? _t("Regular") : _t("One-time");
}

export class DowntimeMachinePicker extends Component
{
    static template = "mes_core.DowntimeMachinePicker";
    static props = {
        machines: Array,
        selected: Array,
        onChange: Function,
        disabled: { type: Boolean, optional: true },
    };

    setup()
    {
        this.state = useState({ term: "" });
    }

    get filtered()
    {
        const term = this.state.term.trim().toLowerCase();
        return term
            ? this.props.machines.filter((machine) => (machine.name || "").toLowerCase().includes(term))
            : this.props.machines;
    }

    isSelected(machineId)
    {
        return this.props.selected.includes(machineId);
    }

    toggle(machineId)
    {
        if (this.props.disabled)
        {
            return;
        }
        const selected = this.isSelected(machineId)
            ? this.props.selected.filter((id) => id !== machineId)
            : [...this.props.selected, machineId];
        this.props.onChange(selected);
    }

    selectShown()
    {
        const ids = new Set(this.props.selected);
        this.filtered.forEach((machine) => ids.add(machine.id));
        this.props.onChange([...ids]);
    }

    clearShown()
    {
        const shown = new Set(this.filtered.map((machine) => machine.id));
        this.props.onChange(this.props.selected.filter((id) => !shown.has(id)));
    }
}

export class DowntimeEventPicker extends Component
{
    static template = "mes_core.DowntimeEventPicker";
    static props = {
        events: Array,
        event: { optional: true },
        onChange: Function,
    };

    setup()
    {
        this.orm = useService("orm");
        this.state = useState({ term: "", open: false, remote: [] });
        this.searchTimer = null;
    }

    get matches()
    {
        const term = this.state.term.trim().toLowerCase();
        const local = this.props.events.filter((event) => !term || (event.name || "").toLowerCase().includes(term));
        const seen = new Set(local.map((event) => event.id));
        const remote = this.state.remote.filter((event) => !seen.has(event.id));
        return [...local, ...remote].slice(0, EVENT_LIMIT);
    }

    get placeholder()
    {
        return this.props.event ? this.props.event.name : _t("Search a reason");
    }

    onFocus()
    {
        this.state.open = true;
    }

    onInput(ev)
    {
        this.state.term = ev.target.value;
        this.state.open = true;
        clearTimeout(this.searchTimer);
        this.searchTimer = setTimeout(() => this.searchRemote(), SEARCH_DELAY_MS);
    }

    async searchRemote()
    {
        const term = this.state.term.trim();
        this.state.remote = term ? await this.orm.call(MODEL, "search_events", [term]) : [];
    }

    pick(event)
    {
        this.props.onChange(event);
        this.state.open = false;
        this.state.term = "";
    }

    close()
    {
        this.state.open = false;
    }
}

export class DowntimeOccurrenceDialog extends Component
{
    static template = "mes_core.DowntimeOccurrenceDialog";
    static components = { Dialog };
    static props = ["close", "group", "options", "onChanged", "openSchedule"];

    when(text)
    {
        return formatWhen(text);
    }

    works(rule)
    {
        return worksText(rule);
    }

    nextVersion(successor)
    {
        return nextVersionText(successor);
    }

    get previousVersionText()
    {
        return _t("Previous version");
    }

    setup()
    {
        this.orm = useService("orm");
        this.actionService = useService("action");
        const group = this.props.group;
        this.weekdays = Info.weekdays("short");
        this.state = useState({
            rule: null,
            start: toInput(group.start),
            end: toInput(group.end || ""),
            untilStopped: group.open_ended,
            scope: "this",
            machineIds: group.machines.map((machine) => machine.id),
            confirmDelete: false,
            error: false,
            busy: false,
        });
        onWillStart(async () =>
        {
            this.state.rule = await this.orm.call(MODEL, "get_rule", [group.rule_id]);
        });
    }

    get group()
    {
        return this.props.group;
    }

    get isWeekly()
    {
        return this.group.kind === "weekly";
    }

    get kindText()
    {
        return kindLabel(this.group.kind);
    }

    get title()
    {
        return this.group.rule_name || this.kindText;
    }

    get statusText()
    {
        return {
            past: _t("Finished"),
            running: _t("Running now"),
            future: _t("Planned"),
            cancelled: _t("Cancelled"),
        }[this.group.status] || "";
    }

    get machinesLocked()
    {
        return this.isWeekly && this.state.scope !== "this";
    }

    get chosenMachines()
    {
        return this.machinesLocked ? this.group.machines.map((machine) => machine.id) : this.state.machineIds;
    }

    get scopes()
    {
        return [
            { key: "this", label: _t("Only this occurrence"),
              hint: _t("The schedule stays as it is, only this downtime moves.") },
            { key: "following", label: _t("This and all following"),
              hint: _t("The schedule changes from this occurrence on; earlier downtime stays as it was.") },
            { key: "series", label: _t("The whole schedule"),
              hint: _t("Every occurrence of this schedule changes, past ones too. Closed shifts are recalculated in the background.") },
        ];
    }

    get chainTexts()
    {
        return (this.state.rule?.chains || []).map((chain) => chainLabel(chain, this.weekdays));
    }

    get isPm()
    {
        return PM_ORIGINS.includes(this.group.origin);
    }

    peopleText(rule)
    {
        if (rule.finished_by)
        {
            return _t("Started by %(start)s, stopped by %(stop)s", { start: rule.started_by, stop: rule.finished_by });
        }
        return _t("Started by %s", rule.started_by);
    }

    get canStop()
    {
        return this.group.status === "running";
    }

    get deleteLabel()
    {
        return this.isWeekly ? _t("Cancel this occurrence") : _t("Delete");
    }

    get resetVisible()
    {
        return this.isWeekly && this.group.moved;
    }

    machineChecked(machineId)
    {
        return this.chosenMachines.includes(machineId);
    }

    toggleMachine(machineId)
    {
        if (this.machinesLocked)
        {
            return;
        }
        const ids = this.state.machineIds;
        this.state.machineIds = ids.includes(machineId) ? ids.filter((id) => id !== machineId) : [...ids, machineId];
    }

    setAllMachines(checked)
    {
        if (!this.machinesLocked)
        {
            this.state.machineIds = checked ? this.group.machines.map((machine) => machine.id) : [];
        }
    }

    setScope(scope)
    {
        this.state.scope = scope;
    }

    fillNowAsEnd()
    {
        this.state.untilStopped = false;
        this.state.end = toInput(nowLocal(this.props.options.tz));
    }

    async run(method, args)
    {
        this.state.busy = true;
        this.state.error = false;
        try
        {
            const result = await this.orm.call(MODEL, method, args);
            this.props.onChanged(result);
            this.props.close();
        }
        catch (error)
        {
            this.state.error = errorMessage(error);
        }
        finally
        {
            this.state.busy = false;
        }
    }

    save()
    {
        if (!this.chosenMachines.length)
        {
            this.state.error = _t("Choose at least one machine.");
            return;
        }
        if (this.isWeekly)
        {
            return this.run("save_occurrence", [this.group.rule_id, this.group.occurrence_start, {
                start: fromInput(this.state.start),
                end: fromInput(this.state.end),
                scope: this.state.scope,
                machine_ids: this.chosenMachines,
            }]);
        }
        return this.run("save_one_time", [this.group.rule_id, {
            start: fromInput(this.state.start),
            end: this.state.untilStopped ? false : fromInput(this.state.end),
            machine_ids: this.chosenMachines,
        }]);
    }

    remove()
    {
        if (!this.state.confirmDelete)
        {
            this.state.confirmDelete = true;
            return;
        }
        return this.run("delete_occurrence", [this.group.rule_id, this.group.occurrence_start, this.chosenMachines]);
    }

    restore()
    {
        return this.run("restore_occurrence", [this.group.rule_id, this.group.occurrence_start,
            this.state.machineIds]);
    }

    stopNow()
    {
        if (this.isWeekly)
        {
            this.fillNowAsEnd();
            this.state.scope = "this";
            return this.save();
        }
        return this.run("stop_rule", [this.group.rule_id, "now"]);
    }

    editSchedule()
    {
        this.props.close();
        this.props.openSchedule(this.group.rule_id);
    }

    async openRecord()
    {
        const action = await this.orm.call(MODEL, "open_rule", [this.group.rule_id]);
        this.props.close();
        await this.actionService.doAction(action);
    }

    openVersion(ruleId)
    {
        this.props.close();
        this.props.openSchedule(ruleId);
    }
}

export class DowntimeScheduleDialog extends Component
{
    static template = "mes_core.DowntimeScheduleDialog";
    static components = { Dialog, DowntimeMachinePicker, DowntimeEventPicker };
    static props = ["close", "ruleId", "options", "onChanged"];

    when(text)
    {
        return formatWhen(text);
    }

    works(rule)
    {
        return worksText(rule);
    }

    nextVersion(successor)
    {
        return nextVersionText(successor);
    }

    get previousVersionText()
    {
        return _t("Previous version");
    }

    setup()
    {
        this.orm = useService("orm");
        this.weekdays = Info.weekdays("short");
        this.longWeekdays = Info.weekdays("long");
        this.state = useState({
            rule: null,
            name: "",
            event: false,
            machineIds: [],
            chains: [],
            stopAt: "",
            choice: null,
            confirmSeries: false,
            error: false,
            busy: false,
        });
        onWillStart(() => this.loadRule(this.props.ruleId));
    }

    async loadRule(ruleId)
    {
        const rule = await this.orm.call(MODEL, "get_rule", [ruleId]);
        Object.assign(this.state, {
            rule,
            name: rule.name,
            event: rule.event,
            machineIds: rule.machines.map((machine) => machine.id),
            chains: rule.chains.map((chain) => ({
                from_day: chain.from_day,
                from_time: clockText(chain.from_minute),
                to_day: chain.to_day,
                to_time: clockText(chain.to_minute),
            })),
            stopAt: "",
            choice: null,
            confirmSeries: false,
            error: false,
        });
    }

    get machines()
    {
        const known = new Set(this.props.options.machines.map((machine) => machine.id));
        const extra = (this.state.rule?.machines || []).filter((machine) => !known.has(machine.id));
        return [...this.props.options.machines, ...extra];
    }

    get dayOptions()
    {
        return this.longWeekdays.map((name, index) => ({ value: index, name }));
    }

    chainHours(chain)
    {
        return formatHours(chainMinutes(chain) / 60);
    }

    setMachines(ids)
    {
        this.state.machineIds = ids;
    }

    setEvent(event)
    {
        this.state.event = event;
    }

    addChain()
    {
        this.state.chains.push({ from_day: 0, from_time: "06:00", to_day: 0, to_time: "14:00" });
    }

    removeChain(index)
    {
        this.state.chains.splice(index, 1);
    }

    setChainDay(chain, field, ev)
    {
        chain[field] = parseInt(ev.target.value, 10);
    }

    values()
    {
        return {
            name: this.state.name,
            event_id: this.state.event ? this.state.event.id : false,
            machine_ids: this.state.machineIds,
            chains: this.state.chains,
        };
    }

    async call(method, args, onDone)
    {
        this.state.busy = true;
        this.state.error = false;
        try
        {
            const result = await this.orm.call(MODEL, method, args);
            onDone(result);
        }
        catch (error)
        {
            this.state.error = errorMessage(error);
        }
        finally
        {
            this.state.busy = false;
        }
    }

    finish(result)
    {
        this.props.onChanged(result);
        this.props.close();
    }

    save(mode = false)
    {
        if (!this.state.chains.length)
        {
            this.state.error = _t("Add at least one downtime period to the week.");
            return;
        }
        if (!this.state.machineIds.length)
        {
            this.state.error = _t("Choose at least one machine.");
            return;
        }
        return this.call("save_schedule", [this.currentRuleId, this.values(), mode], (result) =>
        {
            if (result.needs_choice)
            {
                this.state.choice = result;
                return;
            }
            this.finish(result);
        });
    }

    clearChoice()
    {
        this.state.choice = null;
    }

    get choiceQuestion()
    {
        const running = this.state.choice.running;
        return _t("A downtime of this schedule is running now (%(start)s → %(end)s). How should the new schedule start?", {
            start: formatWhen(running.start),
            end: formatWhen(running.end),
        });
    }

    get keepHint()
    {
        return _t("The old schedule ends at %s, the new one starts at that moment.",
            formatWhen(this.state.choice.running.end));
    }

    saveSeries()
    {
        if (!this.state.confirmSeries)
        {
            this.state.confirmSeries = true;
            return;
        }
        return this.save("series");
    }

    stop(mode)
    {
        const at = mode === "at" ? fromInput(this.state.stopAt) : false;
        if (mode === "at" && !at)
        {
            this.state.error = _t("Set when the schedule stops.");
            return;
        }
        return this.call("stop_rule", [this.currentRuleId, mode, at], (result) => this.finish(result));
    }

    async openVersion(ruleId)
    {
        await this.loadRule(ruleId);
    }

    get currentRuleId()
    {
        return this.state.rule ? this.state.rule.id : this.props.ruleId;
    }
}

export class DowntimePlanWizard extends Component
{
    static template = "mes_core.DowntimePlanWizard";
    static components = { Dialog, DowntimeMachinePicker, DowntimeEventPicker };
    static props = ["close", "options", "onCreated", "machineIds?"];

    when(text)
    {
        return formatWhen(text);
    }

    setup()
    {
        this.orm = useService("orm");
        this.weekdays = Info.weekdays("short");
        this.longWeekdays = Info.weekdays("long");
        const options = this.props.options;
        const now = parseLocal(nowLocal(options.tz));
        const nextHour = now.startOf("hour").plus({ hours: 1 });
        const defaultEvent = options.events.find((event) => event.id === options.default_event_id) || false;
        this.steps = [
            { key: "type", label: _t("Type") },
            { key: "machines", label: _t("Machines") },
            { key: "when", label: _t("When") },
            { key: "reason", label: _t("Reason and name") },
            { key: "review", label: _t("Review") },
        ];
        this.state = useState({
            step: 0,
            kind: false,
            machineIds: [...(this.props.machineIds || [])],
            day: now.toFormat(DAY_FORMAT),
            start: toInput(nextHour.toFormat(LOCAL_FORMAT)),
            end: toInput(nextHour.plus({ hours: 2 }).toFormat(LOCAL_FORMAT)),
            untilStopped: false,
            weeklyMode: "days",
            days: [],
            timeFrom: "06:00",
            timeTo: "14:00",
            block: { from_day: 5, from_time: "06:00", to_day: 0, to_time: "06:00" },
            activeFrom: toInput(now.toFormat(LOCAL_FORMAT)),
            activeUntil: "",
            event: defaultEvent,
            name: "",
            nameTouched: false,
            preview: null,
            error: false,
            busy: false,
        });
    }

    get options()
    {
        return this.props.options;
    }

    get title()
    {
        return _t("Plan downtime");
    }

    hours(value)
    {
        return formatHours(value);
    }

    get dayOptions()
    {
        return this.longWeekdays.map((name, index) => ({ value: index, name }));
    }

    get presets()
    {
        return [
            { key: "workdays", label: _t("Mon–Fri"), days: [0, 1, 2, 3, 4] },
            { key: "weekend", label: _t("Weekend"), days: [5, 6] },
            { key: "everyday", label: _t("Every day"), days: [0, 1, 2, 3, 4, 5, 6] },
        ];
    }

    get kindText()
    {
        return this.state.kind ? kindLabel(this.state.kind) : "";
    }

    get crossesMidnight()
    {
        return clockMinutes(this.state.timeTo) <= clockMinutes(this.state.timeFrom);
    }

    get blockHours()
    {
        return formatHours(chainMinutes(this.state.block) / 60);
    }

    get dailyHours()
    {
        const minutes = ((clockMinutes(this.state.timeTo) - clockMinutes(this.state.timeFrom)) % DAY_MINUTES
            + DAY_MINUTES) % DAY_MINUTES || DAY_MINUTES;
        return formatHours(minutes / 60);
    }

    get oneTimeHours()
    {
        const start = parseLocal(fromInput(this.state.start));
        const end = parseLocal(fromInput(this.state.end));
        if (!start || !end || this.state.untilStopped || end <= start)
        {
            return "";
        }
        return formatHours(end.diff(start, "minutes").minutes / 60);
    }

    get selectedMachines()
    {
        const ids = new Set(this.state.machineIds);
        return this.options.machines.filter((machine) => ids.has(machine.id));
    }

    get machineSummary()
    {
        const machines = this.selectedMachines;
        if (machines.length <= 3)
        {
            return machines.map((machine) => machine.name).join(", ");
        }
        return _t("%s machines", machines.length);
    }

    get whenSummary()
    {
        if (this.state.kind === "one_time")
        {
            const start = parseLocal(fromInput(this.state.start));
            const startText = start ? start.toFormat("ccc d LLL yyyy HH:mm") : "";
            if (this.state.untilStopped)
            {
                return _t("%s, until stopped", startText);
            }
            const end = parseLocal(fromInput(this.state.end));
            return end ? `${startText} → ${end.toFormat("ccc d LLL yyyy HH:mm")}` : startText;
        }
        if (this.state.weeklyMode === "block")
        {
            return chainLabel(this.state.block, this.weekdays);
        }
        const days = [...this.state.days].sort().map((day) => this.weekdays[day]).join(", ");
        return `${days} ${this.state.timeFrom}–${this.state.timeTo}`;
    }

    get suggestedName()
    {
        if (this.state.kind === "one_time")
        {
            const start = parseLocal(fromInput(this.state.start));
            return _t("Planned downtime %s", start ? start.toFormat("d LLL yyyy") : "");
        }
        return _t("Every week: %s", this.whenSummary);
    }

    get finalName()
    {
        return this.state.nameTouched && this.state.name.trim() ? this.state.name.trim() : this.suggestedName;
    }

    get stepError()
    {
        const state = this.state;
        if (state.step === 0 && !state.kind)
        {
            return _t("Choose the kind of downtime.");
        }
        if (state.step === 1 && !state.machineIds.length)
        {
            return _t("Choose at least one machine.");
        }
        if (state.step === 2)
        {
            return this.whenError;
        }
        return false;
    }

    get whenError()
    {
        const state = this.state;
        if (state.kind === "one_time")
        {
            const start = parseLocal(fromInput(state.start));
            const end = parseLocal(fromInput(state.end));
            if (!start)
            {
                return _t("Set when the downtime starts.");
            }
            if (!state.untilStopped && (!end || end <= start))
            {
                return _t("The downtime must end after it starts.");
            }
            return false;
        }
        if (state.weeklyMode === "days" && !state.days.length)
        {
            return _t("Choose at least one day of the week.");
        }
        const from = parseLocal(fromInput(state.activeFrom));
        const until = parseLocal(fromInput(state.activeUntil));
        if (!from)
        {
            return _t("Set when the schedule starts working.");
        }
        if (until && until <= from)
        {
            return _t("The schedule must stop working after it starts.");
        }
        return false;
    }

    chooseKind(kind)
    {
        this.state.kind = kind;
        this.state.preview = null;
        this.state.step = 1;
    }

    setMachines(ids)
    {
        this.state.machineIds = ids;
    }

    setEvent(event)
    {
        this.state.event = event;
    }

    toggleDay(day)
    {
        const days = this.state.days;
        this.state.days = days.includes(day) ? days.filter((value) => value !== day) : [...days, day];
    }

    applyPreset(preset)
    {
        this.state.days = [...preset.days];
    }

    setBlockDay(field, ev)
    {
        this.state.block[field] = parseInt(ev.target.value, 10);
    }

    setMode(mode)
    {
        this.state.weeklyMode = mode;
    }

    shiftLabel(shift)
    {
        const start = Math.round(shift.start_hour * 60);
        const end = (start + Math.round(shift.duration * 60)) % DAY_MINUTES;
        return `${shift.name} ${clockText(start)}–${clockText(end)}`;
    }

    pickShift(shift)
    {
        const startMinutes = Math.round(shift.start_hour * 60);
        const lengthMinutes = Math.round(shift.duration * 60);
        if (this.state.kind === "one_time")
        {
            const day = parseDay(this.state.day);
            const start = day.plus({ minutes: startMinutes });
            this.state.start = toInput(start.toFormat(LOCAL_FORMAT));
            this.state.end = toInput(start.plus({ minutes: lengthMinutes }).toFormat(LOCAL_FORMAT));
            this.state.untilStopped = false;
            return;
        }
        this.state.weeklyMode = "days";
        this.state.timeFrom = clockText(startMinutes);
        this.state.timeTo = clockText((startMinutes + lengthMinutes) % DAY_MINUTES);
    }

    onNameInput(ev)
    {
        this.state.name = ev.target.value;
        this.state.nameTouched = true;
    }

    payload()
    {
        const state = this.state;
        const values = {
            kind: state.kind,
            machine_ids: state.machineIds,
            event_id: state.event ? state.event.id : false,
            name: this.finalName,
        };
        if (state.kind === "one_time")
        {
            return Object.assign(values, {
                start: fromInput(state.start),
                end: state.untilStopped ? false : fromInput(state.end),
            });
        }
        return Object.assign(values, {
            weekly_mode: state.weeklyMode,
            days: state.days,
            time_from: state.timeFrom,
            time_to: state.timeTo,
            block: state.block,
            active_from: fromInput(state.activeFrom),
            active_until: fromInput(state.activeUntil),
        });
    }

    async loadPreview()
    {
        this.state.busy = true;
        this.state.error = false;
        try
        {
            this.state.preview = await this.orm.call(MODEL, "preview_new", [this.payload()]);
            return true;
        }
        catch (error)
        {
            this.state.error = errorMessage(error);
            return false;
        }
        finally
        {
            this.state.busy = false;
        }
    }

    async next()
    {
        const problem = this.stepError;
        if (problem)
        {
            this.state.error = problem;
            return;
        }
        this.state.error = false;
        if (this.state.step === 3 && !(await this.loadPreview()))
        {
            return;
        }
        this.state.step = Math.min(this.state.step + 1, this.steps.length - 1);
    }

    back()
    {
        this.state.error = false;
        this.state.step = Math.max(this.state.step - 1, 0);
    }

    goTo(index)
    {
        if (index < this.state.step)
        {
            this.state.error = false;
            this.state.step = index;
        }
    }

    get periodText()
    {
        const from = formatWhen(this.state.activeFrom);
        const until = formatWhen(this.state.activeUntil);
        return until ? _t("From %(from)s until %(until)s", { from, until }) : _t("From %s, with no end", from);
    }

    get perMachineText()
    {
        return _t("(%s per machine)", formatHours(this.state.preview.weekly_hours));
    }

    get conflictTitle()
    {
        return _t("Overlaps with planned downtime that already exists (%s).", this.state.preview.conflict_count);
    }

    conflictLine(conflict)
    {
        return `${conflict.machine}: ${conflict.rule}, ${this.conflictText(conflict)}`;
    }

    occurrenceText(occurrence)
    {
        const start = parseLocal(occurrence.start);
        const end = parseLocal(occurrence.end);
        if (this.state.kind === "one_time" && this.state.preview?.open_ended)
        {
            return _t("%s, until stopped", start.toFormat("ccc d LLL HH:mm"));
        }
        const endFormat = end.hasSame(start, "day") ? "HH:mm" : "ccc d LLL HH:mm";
        return `${start.toFormat("ccc d LLL HH:mm")} → ${end.toFormat(endFormat)}`;
    }

    chainText(chain)
    {
        return chainLabel(chain, this.weekdays);
    }

    conflictText(conflict)
    {
        const start = parseLocal(conflict.start);
        const end = parseLocal(conflict.end);
        return `${start.toFormat("ccc d LLL HH:mm")} → ${end.toFormat("ccc d LLL HH:mm")}`;
    }

    async create()
    {
        this.state.busy = true;
        this.state.error = false;
        try
        {
            const result = await this.orm.call(MODEL, "create_new", [this.payload()]);
            this.props.onCreated(result);
            this.props.close();
        }
        catch (error)
        {
            this.state.error = errorMessage(error);
        }
        finally
        {
            this.state.busy = false;
        }
    }
}

export class DowntimeCalendar extends Component
{
    static template = "mes_core.DowntimeCalendar";
    static components = { DowntimeMachinePicker };
    static props = ["*"];

    setup()
    {
        this.orm = useService("orm");
        this.actionService = useService("action");
        this.dialog = useService("dialog");
        this.notification = useService("notification");
        this.weekdays = Info.weekdays("short");
        this.longWeekdays = Info.weekdays("long");
        this.visibleMachines = VISIBLE_MACHINES;
        this.chipLimit = CHIP_LIMIT;
        this.state = useState({
            zoom: readStoredZoom(),
            anchor: null,
            machineIds: [],
            draftMachineIds: [],
            kinds: { weekly: true, one_time: true },
            options: null,
            view: null,
            loading: false,
            expanded: {},
            machineMenu: false,
        });
        onWillStart(async () =>
        {
            this.state.options = await this.orm.call(MODEL, "get_options", []);
            this.state.anchor = this.state.options.today;
            await this.load();
        });
    }

    get zooms()
    {
        return [
            { key: "week", label: _t("Week") },
            { key: "weeks", label: _t("Weeks") },
            { key: "months", label: _t("Months") },
        ];
    }

    get kindSections()
    {
        return KINDS.filter((kind) => this.state.kinds[kind]).map((kind) => ({ key: kind, label: kindLabel(kind) }));
    }

    get allKinds()
    {
        return KINDS.map((kind) => ({ key: kind, label: kindLabel(kind) }));
    }

    get selectedKinds()
    {
        return KINDS.filter((kind) => this.state.kinds[kind]);
    }

    get title()
    {
        const view = this.state.view;
        if (!view)
        {
            return "";
        }
        const first = parseDay(view.first);
        const last = parseDay(view.last);
        if (view.zoom === "week")
        {
            const firstFormat = first.hasSame(last, "year") ? "d LLL" : "d LLL yyyy";
            return `${first.toFormat(firstFormat)} – ${last.toFormat("d LLL yyyy")}`;
        }
        if (view.zoom === "weeks")
        {
            return parseDay(view.anchor).toFormat("LLLL yyyy");
        }
        return parseDay(view.anchor).toFormat("yyyy");
    }

    get machineFilterLabel()
    {
        const count = this.state.machineIds.length;
        if (!count)
        {
            return _t("All machines");
        }
        if (count === 1)
        {
            const machine = this.state.options.machines.find((item) => item.id === this.state.machineIds[0]);
            return machine ? machine.name : _t("1 machine");
        }
        return _t("%s machines", count);
    }

    totalText(kind)
    {
        const stats = this.state.view.totals[kind];
        return _t("%(count)s downtimes · %(hours)s · %(machines)s machines", {
            count: stats.count,
            hours: formatHours(stats.hours),
            machines: stats.machines.length,
        });
    }

    async load()
    {
        this.state.loading = true;
        try
        {
            this.state.view = await this.orm.call(MODEL, "get_view", [
                this.state.zoom,
                this.state.anchor,
                this.state.machineIds,
                this.selectedKinds,
            ]);
        }
        finally
        {
            this.state.loading = false;
        }
    }

    setZoom(zoom, anchor = false)
    {
        this.state.zoom = zoom;
        if (anchor)
        {
            this.state.anchor = anchor;
        }
        storeZoom(zoom);
        return this.load();
    }

    goPrevious()
    {
        this.state.anchor = this.state.view.previous;
        return this.load();
    }

    goNext()
    {
        this.state.anchor = this.state.view.next;
        return this.load();
    }

    goToday()
    {
        this.state.anchor = this.state.options.today;
        return this.load();
    }

    onJump(ev)
    {
        if (ev.target.value)
        {
            this.state.anchor = ev.target.value;
            return this.load();
        }
    }

    toggleKind(kind)
    {
        this.state.kinds[kind] = !this.state.kinds[kind];
        if (!this.selectedKinds.length)
        {
            KINDS.filter((other) => other !== kind).forEach((other) => (this.state.kinds[other] = true));
        }
        return this.load();
    }

    toggleMachineMenu()
    {
        this.state.draftMachineIds = [...this.state.machineIds];
        this.state.machineMenu = !this.state.machineMenu;
    }

    setDraftMachines(ids)
    {
        this.state.draftMachineIds = ids;
    }

    closeMachineMenu()
    {
        this.state.machineMenu = false;
    }

    applyMachines()
    {
        this.state.machineIds = [...this.state.draftMachineIds];
        this.state.machineMenu = false;
        return this.load();
    }

    clearMachines()
    {
        this.state.machineIds = [];
        this.state.machineMenu = false;
        return this.load();
    }

    toggleExpanded(key)
    {
        this.state.expanded[key] = !this.state.expanded[key];
    }

    dayName(day)
    {
        return this.longWeekdays[parseDay(day.date).weekday - 1];
    }

    dayDate(day)
    {
        return parseDay(day.date).toFormat("d LLL");
    }

    cardTime(group, day)
    {
        const date = parseDay(day.date);
        const start = parseLocal(group.start);
        const startText = start.hasSame(date, "day") ? start.toFormat("HH:mm") : start.toFormat("ccc HH:mm");
        if (group.open_ended)
        {
            return `${startText} → ${_t("until stopped")}`;
        }
        const end = parseLocal(group.end);
        let endText = end.toFormat("ccc HH:mm");
        if (end.hasSame(date, "day"))
        {
            endText = end.toFormat("HH:mm");
        }
        else if (+end === +date.plus({ days: 1 }))
        {
            endText = "24:00";
        }
        return `${startText} → ${endText}`;
    }

    cardClass(group)
    {
        return {
            [`o_kind_${group.kind}`]: true,
            [`o_status_${group.status}`]: true,
            o_projected: group.projected,
            o_moved: group.moved,
            o_archived: !group.rule_active,
        };
    }

    cardStyle(group)
    {
        return group.event && group.event.color ? `--o-mes-dtc-event: ${group.event.color};` : "";
    }

    machineNames(group)
    {
        return group.machines.map((machine) => machine.name).join(", ");
    }

    machineCount(group)
    {
        return _t("%s machines", group.count);
    }

    isPm(group)
    {
        return PM_ORIGINS.includes(group.origin);
    }

    hours(value)
    {
        return formatHours(value);
    }

    statText(stats)
    {
        return _t("%(count)s downtimes · %(hours)s", { count: stats.count, hours: formatHours(stats.hours) });
    }

    weekNumber(week)
    {
        return _t("W%s", week.number);
    }

    weekRange(week)
    {
        const start = parseDay(week.start);
        const end = parseDay(week.end);
        return `${start.toFormat("d LLL")} – ${end.toFormat("d LLL")}`;
    }

    monthName(month)
    {
        return parseDay(month.start).toFormat("LLLL");
    }

    visibleChips(machines, key)
    {
        return this.state.expanded[key] ? machines : machines.slice(0, CHIP_LIMIT);
    }

    moreLabel(machines, key)
    {
        return this.state.expanded[key] ? _t("Show less") : _t("+%s more", machines.length - CHIP_LIMIT);
    }

    monthRows(month)
    {
        const rows = new Map();
        for (const kind of this.selectedKinds)
        {
            for (const machine of month[kind].machines)
            {
                const row = rows.get(machine.id) || { id: machine.id, name: machine.name, total: 0 };
                row[kind] = machine;
                row.total += machine.hours;
                rows.set(machine.id, row);
            }
        }
        return [...rows.values()].sort((a, b) => b.total - a.total || (a.name || "").localeCompare(b.name || ""));
    }

    visibleMonthRows(month)
    {
        const rows = this.monthRows(month);
        return this.state.expanded[month.start] ? rows : rows.slice(0, CHIP_LIMIT);
    }

    afterChange(result)
    {
        this.notification.add(_t("Planned downtime saved."), { type: "success" });
        return this.load();
    }

    openGroup(group)
    {
        this.dialog.add(DowntimeOccurrenceDialog, {
            group,
            options: this.state.options,
            onChanged: (result) => this.afterChange(result),
            openSchedule: (ruleId) => this.openSchedule(ruleId),
        });
    }

    openSchedule(ruleId)
    {
        this.dialog.add(DowntimeScheduleDialog, {
            ruleId,
            options: this.state.options,
            onChanged: (result) => this.afterChange(result),
        });
    }

    openPlan()
    {
        this.dialog.add(DowntimePlanWizard, {
            options: this.state.options,
            machineIds: this.state.machineIds,
            onCreated: (result) =>
            {
                this.notification.add(_t("Planned downtime created."), { type: "success" });
                this.state.zoom = "week";
                storeZoom("week");
                this.state.anchor = result.anchor || this.state.anchor;
                return this.load();
            },
        });
    }

    openScheduleChange()
    {
        return this.actionService.doAction("mes_core.action_mes_downtime_schedule_change", {
            additionalContext: { default_machine_ids: this.state.machineIds || [], dialog_size: "extra-large" },
            onClose: () => this.load(),
        });
    }

    openRecords()
    {
        return this.actionService.doAction("mes_core.action_mes_planned_downtime");
    }
}

registry.category("actions").add("mes_core.downtime_calendar", DowntimeCalendar);
