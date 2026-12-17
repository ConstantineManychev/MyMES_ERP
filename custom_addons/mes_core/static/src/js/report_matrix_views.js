/** @odoo-module **/

import { registry } from "@web/core/registry";
import { useSetupAction } from "@web/webclient/actions/action_hook";
import { pivotView } from "@web/views/pivot/pivot_view";
import { PivotController } from "@web/views/pivot/pivot_controller";
import { PivotModel } from "@web/views/pivot/pivot_model";
import { graphView } from "@web/views/graph/graph_view";
import { GraphModel } from "@web/views/graph/graph_model";

const TABLE_STATE = "mesReportTable";
const PIVOT_CONTEXT_KEYS = ["pivot_measures", "pivot_row_groupby", "pivot_column_groupby"];
const GRAPH_CONTEXT_KEYS = [
    "graph_measure",
    "graph_groupbys",
    "graph_mode",
    "graph_order",
    "graph_stacked",
    "graph_cumulated",
];

function withoutKeys(context, keys)
{
    const result = { ...context };
    for (const key of keys)
    {
        delete result[key];
    }
    return result;
}

function sameList(left, right)
{
    return JSON.stringify(left || []) === JSON.stringify(right || []);
}

function startsWithTime(fields, groupBys)
{
    if (!groupBys.length)
    {
        return false;
    }
    const name = String(groupBys[0]).split(":")[0];
    const field = fields[name];
    return name === "period_name" || Boolean(field && ["date", "datetime"].includes(field.type));
}

function chartGroupBy(fields, rows, cols)
{
    if (startsWithTime(fields, rows) && !startsWithTime(fields, cols))
    {
        return [...rows, ...cols];
    }
    return [...cols, ...rows];
}

export class MesReportPivotModel extends PivotModel
{
    setup(params, ...rest)
    {
        super.setup(params, ...rest);
        this.actionContextUsed = Boolean(params.data);
    }

    async load(searchParams)
    {
        const context = this.actionContextUsed
            ? withoutKeys(searchParams.context, PIVOT_CONTEXT_KEYS)
            : searchParams.context;
        this.actionContextUsed = true;
        return super.load({ ...searchParams, context });
    }

    tableState()
    {
        const { fullRowGroupBys, fullColGroupBys, activeMeasures } = this.metaData;
        return {
            rows: [...fullRowGroupBys],
            cols: [...fullColGroupBys],
            measures: [...activeMeasures],
            searchGroupBy: [...((this.searchParams && this.searchParams.groupBy) || [])],
        };
    }
}

export class MesReportPivotController extends PivotController
{
    setup()
    {
        super.setup();
        useSetupAction({
            getGlobalState: () => ({ [TABLE_STATE]: this.model.tableState() }),
        });
    }
}

export class MesReportGraphModel extends GraphModel
{
    setup(params, ...rest)
    {
        const { mesTable, ...metaData } = params;
        super.setup(metaData, ...rest);
        this.table = mesTable || null;
    }

    async load(searchParams)
    {
        let context = searchParams.context;
        let groupBy = searchParams.groupBy;
        if (this.metaData.actionContextUsed || this.table)
        {
            context = withoutKeys(context, GRAPH_CONTEXT_KEYS);
        }
        if (this.table)
        {
            const rows = groupBy.length && !sameList(groupBy, this.table.searchGroupBy)
                ? groupBy
                : this.table.rows;
            groupBy = chartGroupBy(this.metaData.fields || {}, rows, this.table.cols);
            this.initialGroupBy = groupBy;
            const measures = JSON.stringify(this.table.measures);
            if (measures !== this.metaData.tableMeasures && this.table.measures.length)
            {
                this.metaData = { ...this.metaData, measure: this.table.measures[0], tableMeasures: measures };
            }
        }
        this.metaData = { ...this.metaData, actionContextUsed: true };
        return super.load({ ...searchParams, context, groupBy });
    }

    _getProcessedDataPoints()
    {
        if (this.metaData.mode !== "line")
        {
            return super._getProcessedDataPoints();
        }
        const lineMetaData = this.metaData;
        this.metaData = { ...lineMetaData, mode: "bar" };
        try
        {
            return super._getProcessedDataPoints();
        }
        finally
        {
            this.metaData = lineMetaData;
        }
    }
}

export const mesReportPivotView = {
    ...pivotView,
    Controller: MesReportPivotController,
    Model: MesReportPivotModel,
};

export const mesReportGraphView = {
    ...graphView,
    Model: MesReportGraphModel,
    props: (genericProps, view) =>
    {
        const props = graphView.props(genericProps, view);
        const table = (genericProps.globalState && genericProps.globalState[TABLE_STATE]) || null;
        return { ...props, modelParams: { ...props.modelParams, mesTable: table } };
    },
};

registry.category("views").add("mes_report_pivot", mesReportPivotView);
registry.category("views").add("mes_report_graph", mesReportGraphView);
