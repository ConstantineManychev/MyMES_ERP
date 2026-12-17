/** @odoo-module **/

export function groupBySystem(rows) {
    const groups = [];
    for (const row of rows || []) {
        const last = groups[groups.length - 1];
        if (last && last.system === row.system) {
            last.rows.push(row);
        } else {
            groups.push({ system: row.system, rows: [row] });
        }
    }
    return groups;
}

export function countComponentProblems(components) {
    return (components || []).filter((row) => row.status !== "ok").length;
}
