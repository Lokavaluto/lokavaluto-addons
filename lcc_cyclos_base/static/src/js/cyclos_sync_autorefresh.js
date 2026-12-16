/** @odoo-module **/

import { registry } from "@web/core/registry";
import { browser } from "@web/core/browser/browser";
import { standardFieldProps } from "@web/views/fields/standard_field_props";

import { Component, onWillUnmount, useEffect } from "@odoo/owl";

/**
 * Reload a Cyclos synchronization plan while the scheduled action builds or
 * sends its attempts (``in_progress``), so that the form shows their outcome
 * without the user reloading the page. Stops once nothing is in progress,
 * and never reloads over unsaved edits.
 */
export class CyclosSyncAutoRefresh extends Component {
    setup() {
        this.timer = null;
        useEffect(
            (inProgress) => {
                if (inProgress) {
                    this.schedule();
                }
                return () => this.cancel();
            },
            () => [this.props.value]
        );
        onWillUnmount(() => this.cancel());
    }

    schedule() {
        this.cancel();
        this.timer = browser.setTimeout(() => this.refresh(), CyclosSyncAutoRefresh.delay);
    }

    cancel() {
        if (this.timer) {
            browser.clearTimeout(this.timer);
            this.timer = null;
        }
    }

    async refresh() {
        this.timer = null;
        const record = this.props.record;
        await record.askChanges(); // commits what is being typed, so that isDirty is right
        if (!record.isDirty) {
            // Changes typed while reloading are kept.
            await record.load({}, { keepChanges: true });
            record.model.notify();
        }
        // A change of the value re-runs the effect; otherwise keep polling.
        if (record.data[this.props.name] && !this.timer) {
            this.schedule();
        }
    }
}

/** Milliseconds between two reloads. */
CyclosSyncAutoRefresh.delay = 3000;
CyclosSyncAutoRefresh.template = "lcc_cyclos_base.CyclosSyncAutoRefresh";
CyclosSyncAutoRefresh.props = { ...standardFieldProps };
CyclosSyncAutoRefresh.supportedTypes = ["boolean"];

registry.category("fields").add("cyclos_sync_autorefresh", CyclosSyncAutoRefresh);
