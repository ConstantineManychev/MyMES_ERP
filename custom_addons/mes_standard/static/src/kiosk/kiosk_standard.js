/** @odoo-module **/

import { useState } from "@odoo/owl";
import { patch } from "@web/core/utils/patch";
import { _t } from "@web/core/l10n/translation";
import { KioskAction } from "@mes_core/js/kiosk/kiosk_action";
import { meshRpc } from "@mes_core/js/kiosk/mesh_rpc";
import { countComponentProblems, groupBySystem } from "./kiosk_standard_logic";

patch(KioskAction.prototype, {
    setup() {
        super.setup(...arguments);
        this.standardUi = useState({
            open: false,
            loading: false,
            data: null,
            tab: "settings",
        });
    },

    get standardAvailable() {
        return Boolean(this.state.data?.standard_available);
    },

    get standardSettingGroups() {
        return groupBySystem(this.standardUi.data?.settings);
    },

    get standardComponentGroups() {
        return groupBySystem(this.standardUi.data?.components);
    },

    get standardComponentProblems() {
        return countComponentProblems(this.standardUi.data?.components);
    },

    async openStandard() {
        Object.assign(this.standardUi, { open: true, loading: true, data: null });
        try {
            const res = await meshRpc("/mes/kiosk/standard", {
                workcenter_id: this.state.workcenterId,
            });
            if (!res.ok) {
                this.notification.add(res.error || _t("Cannot load the machine standard."), { type: "warning" });
                this.closeStandard();
                return;
            }
            this.standardUi.data = res;
            this.standardUi.tab = res.settings.length ? "settings" : "components";
        } catch (err) {
            this.notification.add(_t("Error: ") + err.message, { type: "danger" });
            this.closeStandard();
            return;
        }
        this.standardUi.loading = false;
    },

    closeStandard() {
        Object.assign(this.standardUi, { open: false, loading: false, data: null });
    },

    selectStandardTab(tab) {
        this.standardUi.tab = tab;
    },
});
