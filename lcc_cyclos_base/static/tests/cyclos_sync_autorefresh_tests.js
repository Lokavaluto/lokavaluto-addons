/** @odoo-module **/

import { click, editInput, getFixture, nextTick, patchWithCleanup } from "@web/../tests/helpers/utils";
import { createWebClient, doAction } from "@web/../tests/webclient/helpers";
import { makeView, setupViewRegistries } from "@web/../tests/views/helpers";
import { CyclosSyncAutoRefresh } from "@lcc_cyclos_base/js/cyclos_sync_autorefresh";
import { FormController } from "@web/views/form/form_controller";

let serverData;
let target;
let scheduled;

/** Fire the refresh the widget scheduled, as its timer would. */
async function elapse() {
    const widgets = scheduled.splice(0);
    for (const widget of widgets) {
        await widget.refresh();
    }
    await nextTick();
    return widgets.length;
}

QUnit.module("lcc_cyclos_base", (hooks) => {
    hooks.beforeEach(() => {
        target = getFixture();
        scheduled = [];
        serverData = {
            models: {
                "cyclos.user.sync.preview": {
                    fields: {
                        name: { string: "Name", type: "char" },
                        in_progress: { string: "In progress", type: "boolean" },
                    },
                    records: [{ id: 1, name: "Preview", in_progress: true }],
                },
            },
        };
        setupViewRegistries();
        // Timers are driven by the test: each refresh happens on elapse().
        patchWithCleanup(CyclosSyncAutoRefresh.prototype, {
            schedule() {
                scheduled.push(this);
            },
            cancel() {
                scheduled = scheduled.filter((widget) => widget !== this);
            },
        });
        // web_m2x_options (OCA), when installed alongside, makes the form view
        // read its settings from a session the test environment does not fill.
        if (FormController.prototype._setSubViewLimit) {
            patchWithCleanup(FormController.prototype, { async _setSubViewLimit() {} });
        }
    });

    QUnit.module("CyclosSyncAutoRefresh");

    const arch = `
        <form>
            <field name="in_progress" widget="cyclos_sync_autorefresh"/>
            <field name="name"/>
        </form>`;

    function countReads(onRead) {
        const counter = { reads: 0 };
        counter.mockRPC = (route, args) => {
            if (args.method === "read") {
                counter.reads++;
                if (onRead) {
                    onRead(counter.reads);
                }
            }
        };
        return counter;
    }

    const resModel = "cyclos.user.sync.preview";
    QUnit.test("preview dialog polls, reopens on Apply and refreshes the plan on Close", async function (assert) {
        const plan = { id: 1, name: "Before" };
        const preview = serverData.models[resModel].records[0];
        serverData.models.plan = { fields: { name: { string: "Name", type: "char" } }, records: [plan] };
        serverData.views = {
            "plan,false,search": "<search/>",
            [`${resModel},false,search`]: "<search/>",
            "plan,false,form": `<form edit="0"><field name="name"/><button type="object" name="action_preview"/></form>`,
            [`${resModel},false,form`]: `<form edit="0">
                <field name="in_progress" widget="cyclos_sync_autorefresh"/>
                <field name="name"/>
                <footer><button type="object" name="action_apply"/><button type="object" name="action_close"/></footer>
            </form>`,
        };
        const webClient = await createWebClient({
            serverData,
            mockRPC(route, args) {
                if (args.method === "read" && args.model === resModel) {
                    return [{ ...preview }];
                }
                if (args.method === "read" && args.model === "plan") {
                    return [{ ...plan }];
                }
                if (args.method === "action_preview" || args.method === "action_apply") {
                    if (args.method === "action_apply") {
                        Object.assign(preview, { name: "Applying", in_progress: true });
                    }
                    return { type: "ir.actions.act_window", name: "Preview", res_model: resModel,
                        views: [[false, "form"]], res_id: 1, target: "new", context: { dialog_size: "extra-large" } };
                }
                if (args.method === "action_close") {
                    return { type: "ir.actions.act_window_close" };
                }
            },
        });
        await doAction(webClient, { type: "ir.actions.act_window", res_model: "plan", res_id: 1, views: [[false, "form"]] });
        await click(target, "button[name=action_preview]");
        assert.containsOnce(target, ".modal-xl .o_cyclos_sync_autorefresh");
        await click(target, ".modal-header .btn-close");
        assert.containsNone(target, ".modal");
        assert.strictEqual(await elapse(), 0, "dismissing the dialog cancels polling");
        await click(target, "button[name=action_preview]");
        assert.containsOnce(target, ".modal-xl .o_cyclos_sync_autorefresh");
        Object.assign(preview, { name: "Ready", in_progress: false });
        assert.strictEqual(await elapse(), 1);
        assert.strictEqual(target.querySelector(".modal .o_field_widget[name=name]").textContent, "Ready");
        assert.strictEqual(await elapse(), 0);
        await click(target, ".modal button[name=action_apply]");
        assert.containsOnce(target, ".modal-xl .o_cyclos_sync_autorefresh");
        assert.strictEqual(await elapse(), 1);
        Object.assign(preview, { name: "Done", in_progress: false });
        plan.name = "After";
        assert.strictEqual(await elapse(), 1);
        assert.strictEqual(await elapse(), 0);
        assert.strictEqual(target.querySelector(".modal .o_field_widget[name=name]").textContent, "Done");
        await click(target, ".modal button[name=action_close]");
        assert.containsNone(target, ".modal");
        assert.strictEqual(target.querySelector(".o_field_widget[name=name]").textContent, "After");
    });

    QUnit.test("reloads the preview while it is in progress, then stops", async function (assert) {
        const rpc = countReads((reads) => {
            if (reads === 3) {
                // The scheduled action finished between two reloads.
                Object.assign(serverData.models[resModel].records[0], { in_progress: false, name: "Preview ready" });
            }
        });
        await makeView({ type: "form", resModel, resId: 1, serverData, arch, mockRPC: rpc.mockRPC });
        assert.containsOnce(target, ".o_cyclos_sync_autorefresh", "the user sees that the page updates itself");
        assert.strictEqual(rpc.reads, 1);
        assert.strictEqual(await elapse(), 1, "a reload is planned while in progress");
        assert.strictEqual(rpc.reads, 2);
        assert.strictEqual(await elapse(), 1, "and another one while still in progress");
        assert.strictEqual(rpc.reads, 3);
        assert.containsNone(target, ".o_cyclos_sync_autorefresh", "the indicator disappears once done");
        assert.strictEqual(target.querySelector(".o_field_widget[name='name'] input").value, "Preview ready",
            "the reloaded values are shown");
        assert.strictEqual(await elapse(), 0, "no more reload once nothing is in progress");
        assert.strictEqual(rpc.reads, 3);
    });

    QUnit.test("does not reload an idle preview", async function (assert) {
        serverData.models[resModel].records[0].in_progress = false;
        const rpc = countReads();
        await makeView({ type: "form", resModel, resId: 1, serverData, arch, mockRPC: rpc.mockRPC });
        assert.containsNone(target, ".o_cyclos_sync_autorefresh");
        assert.strictEqual(await elapse(), 0);
        assert.strictEqual(rpc.reads, 1);
    });

    QUnit.test("never discards unsaved edits of the preview", async function (assert) {
        const rpc = countReads();
        await makeView({ type: "form", resModel, resId: 1, serverData, arch, mockRPC: rpc.mockRPC });
        await editInput(target, ".o_field_widget[name='name'] input", "Being renamed");
        assert.strictEqual(await elapse(), 1);
        assert.strictEqual(rpc.reads, 1, "no reload while the form holds unsaved changes");
        assert.strictEqual(target.querySelector(".o_field_widget[name='name'] input").value, "Being renamed");
        assert.strictEqual(scheduled.length, 1, "the page tries again later");
    });
});
