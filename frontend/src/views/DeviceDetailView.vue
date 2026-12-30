<template>
  <div>
    <div class="page-head" :class="{ compact: embedded }">
      <div class="row" style="flex-wrap: wrap">
        <button v-if="!embedded" @click="$emit('back')">{{ t("detail.back") }}</button>
        <h1 style="font-size: 0.98rem">{{ device?.marketing || device?.name || udid }}</h1>
        <span
          v-if="device"
          class="pill mono"
          :class="isAndroid ? (device.connected ? 'on' : 'off') : (isZeroWdaBadge ? (device.connected ? 'on' : 'off') : (device.wda_running ? 'on' : 'off'))"
        >
          {{
            isAndroid
              ? `Scrcpy ${device.connected ? t("detail.androidReady") : t("detail.androidDown")}`
              : (isZeroWdaBadge ? t("detail.zeroWda") : `WDA ${device.wda_running ? t("detail.wdaRunning") : t("detail.wdaDown")}`)
          }}
        </span>
        <button
          v-if="!isAndroid && hidStatus?.configured"
          type="button"
          class="pill mono hid-pill"
          :class="hidPillClass"
          :title="hidTooltip"
          :disabled="hidSwitching"
          @click="cycleHidMode"
        >
          {{ hidPillLabel }}
        </button>
        <button
          v-if="!isAndroid && hidStatus?.configured"
          type="button"
          class="pill mono hid-pill"
          :title="t('hid.orientTooltip')"
          :disabled="hidOrientSwitching"
          @click="cycleHidOrientation"
        >
          {{ t("hid.orientPrefix") }} · {{ hidOrientLabel }}
        </button>
        <button
          v-if="!isAndroid && hidStatus?.configured"
          type="button"
          class="pill mono hid-pill"
          :title="t('hid.healTooltip')"
          :disabled="hidHealing"
          @click="runHidHeal"
        >
          {{ hidHealing ? t("hid.healing") : t("hid.healBtn") }}
        </button>
        <span v-if="device?.node_id && device.node_id !== 'local'" class="pill warn mono">{{ device.node_id }}</span>
        <!-- Connection controls live with the WDA status, not in the left column. -->
        <span style="flex: 1 1 auto" />
        <!-- Normal user who hasn't claimed this device: steer them to 占用
             (the ReservationCard) instead of a 连接 button that would 403. -->
        <span v-if="!canCtl" class="pill off">{{ t("reservation.reserveToControl") }}</span>
        <button
          v-else-if="!device?.connected"
          class="primary"
          :disabled="connecting"
          @click="connectDevice"
        >
          {{ connecting ? t("detail.connecting") : t("detail.connect") }}
        </button>
        <button
          v-if="device?.connected"
          class="danger"
          :disabled="disconnecting"
          @click="disconnectDevice"
        >
          {{ disconnecting ? t("detail.disconnecting") : t("detail.disconnect") }}
        </button>
      </div>
    </div>

    <!-- Quick device switcher (only outside embedded workbench tabs) -->
    <DeviceStrip
      v-if="!embedded && devices.length > 1"
      :devices="devices"
      :current="udid"
      @select="$emit('select', $event)"
    />

    <div v-if="sleeping" class="banner warn row between wrap">
      <span>{{ t("workbench.sleepingBanner") }}</span>
      <button type="button" class="primary" @click="$emit('wake')">{{ t("workbench.wakeTab") }}</button>
    </div>
    <div v-if="connecting" class="banner warn">
      {{ t("detail.connectingBanner") }}
    </div>
    <div v-if="err" class="banner err">{{ err }}</div>

    <div class="stage" :class="{ 'with-drawer': showPanels, 'no-left': !inspectorOpen }">
      <!-- LEFT: reservation + device info + connection actions
           (mirrors Android's stage-left: Reservation · QuickInfo · QuickActions) -->
      <div v-if="inspectorOpen" class="stage-left">
        <ReservationCard :udid="udid" />
        <DeviceInfoCard :udid="udid" />
        <QuickActionsCard :udid="udid" />
      </div>

      <!-- CENTER: live screen. The footer "更多" button toggles the control panel. -->
      <DeviceStage
        :udid="udid"
        :connected="canCtl && !!device?.connected && !sleeping"
        :more-open="showPanels"
        @toggle-more="showPanels = !showPanels"
        @open-qr="openQrTab"
      />

      <!-- RIGHT control panel — hidden by default, docks as a third column when
           "更多" is pressed (no overlay/page-shift; the device just recenters). -->
      <aside v-if="showPanels" class="panel-drawer" role="region">
        <div class="panel-drawer-head">
        <div class="tabs" role="tablist">
          <button
            v-for="tb in tabs"
            :key="tb.key"
            class="tab"
            :class="{ active: tab === tb.key }"
            role="tab"
            :aria-selected="tab === tb.key"
            @click="tab = tb.key"
          >
            {{ tb.label }}
          </button>
        </div>
        <button class="drawer-close" :title="t('detail.close')" @click="showPanels = false">✕</button>
      </div>
      <!-- v-show (not v-if) keeps panels mounted so typed input, the log
           subscription and fetched lists survive tab switches. -->
      <div class="panel-drawer-body" role="tabpanel">
        <ControlPanel v-show="tab === 'control'" :udid="udid" />
        <QrPanel v-show="tab === 'qr'" :udid="udid" :active="showPanels && tab === 'qr'" />
        <ReplayPanel v-show="tab === 'replay'" :udid="udid" />
        <AutomationPanel v-if="!isAndroid" v-show="tab === 'automation'" :udid="udid" />
        <AppsPanel v-show="tab === 'apps'" :udid="udid" />
        <FilesPanel v-show="tab === 'files'" :udid="udid" />
        <LogPanel v-show="tab === 'logs'" :udid="udid" :connected="!!device?.connected" />
      </div>
      </aside>
    </div>

    <IosTaskSwitcherModal
      v-if="!isAndroid && taskSwitcherUdid === udid"
      :udid="udid"
      @close="closeTaskSwitcher()"
    />
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import DeviceStage from "../components/DeviceStage.vue";
import DeviceInfoCard from "../components/DeviceInfoCard.vue";
import ReservationCard from "../components/ReservationCard.vue";
import QuickActionsCard from "../components/QuickActionsCard.vue";
import ControlPanel from "../components/ControlPanel.vue";
import QrPanel from "../components/QrPanel.vue";
import ReplayPanel from "../components/ReplayPanel.vue";
import AutomationPanel from "../components/AutomationPanel.vue";
import AppsPanel from "../components/AppsPanel.vue";
import FilesPanel from "../components/FilesPanel.vue";
import LogPanel from "../components/LogPanel.vue";
import DeviceStrip from "../components/DeviceStrip.vue";
import IosTaskSwitcherModal from "../components/IosTaskSwitcherModal.vue";
import { useDevices } from "../composables/useDevices";
import { useReservations } from "../composables/useReservations";
import { useTaskSwitcher } from "../composables/useTaskSwitcher";
import { useToast } from "../composables/useToast";
import { controlApi } from "../api/control";
import { useUiI18n } from "../composables/useUiI18n";

const props = defineProps({
  udid: { type: String, required: true },
  autoConnect: { type: Boolean, default: true },
  embedded: { type: Boolean, default: false },
  sleeping: { type: Boolean, default: false },
  inspectorOpen: { type: Boolean, default: true },
});
const emit = defineEmits(["back", "select", "wake"]);

const { t } = useUiI18n();
const { push: pushToast } = useToast();
const { devices, connect, disconnect, zeroWda } = useDevices();
const { canControl } = useReservations();
const { taskSwitcherUdid, closeTaskSwitcher } = useTaskSwitcher();
const hidStatus = ref(null);
const hidSwitching = ref(false);
const hidOrientSwitching = ref(false);
const hidHealing = ref(false);
let hidPollTimer = null;
let hidPollStopped = false;
const isZeroWdaBadge = computed(
  () => !isAndroid.value && zeroWda.value && !!hidStatus.value?.configured && !device.value?.wda_running,
);

function clearHidPoll() {
  if (hidPollTimer) {
    clearTimeout(hidPollTimer);
    hidPollTimer = null;
  }
}

function scheduleHidPoll() {
  clearHidPoll();
  if (hidPollStopped || isAndroid.value || !hidStatus.value?.configured) return;
  const delay = hidStatus.value.ble_connected ? 15000 : 4000;
  hidPollTimer = setTimeout(async () => {
    if (hidPollStopped) return;
    await loadHidStatus(true);
    scheduleHidPoll();
  }, delay);
}

async function loadHidStatus(refresh = false) {
  if (isAndroid.value || !props.udid) {
    hidStatus.value = null;
    clearHidPoll();
    return;
  }
  try {
    hidStatus.value = await controlApi.getHidStatus(props.udid, refresh);
  } catch {
    hidStatus.value = null;
  }
}

const hidPillClass = computed(() => {
  const st = hidStatus.value;
  if (!st?.configured) return "off";
  if (st.mode === "wda") return "warn";
  return st.active_channel === "hid" ? "on" : "off";
});

const hidPillLabel = computed(() => {
  const st = hidStatus.value;
  if (!st?.configured) return "";
  if (st.mode === "wda") return "HID · WDA";
  if (st.active_channel === "hid") {
    return `HID · ${st.mode === "hid" ? t("hid.forced") : t("hid.connected")}`;
  }
  return `HID · ${t("hid.offline")}`;
});

const hidTooltip = computed(() => {
  const st = hidStatus.value;
  if (!st?.configured) return "";
  const parts = [];
  if (st.ble_name) parts.push(st.ble_name);
  if (st.fw_version) parts.push(`v${st.fw_version}`);
  if (typeof st.rssi === "number") parts.push(`${st.rssi} dBm`);
  parts.push(t("hid.clickToSwitch"));
  return parts.join(" · ");
});

async function cycleHidMode() {
  if (!hidStatus.value?.configured || hidSwitching.value) return;
  const order = ["auto", "wda", "hid"];
  const cur = hidStatus.value.mode || "auto";
  const next = order[(order.indexOf(cur) + 1) % order.length];
  hidSwitching.value = true;
  try {
    hidStatus.value = await controlApi.setHidMode(props.udid, next);
    pushToast(t("hid.modeSwitched", { mode: next.toUpperCase() }), "ok");
  } catch (e) {
    pushToast(e?.message || t("errors.generic"), "err");
  } finally {
    hidSwitching.value = false;
  }
}

const ORIENT_LABEL_KEYS = {
  auto: "hid.orientAuto",
  portrait: "hid.orientPortrait",
  landscape_right: "hid.orientLandscapeRight",
  landscape_left: "hid.orientLandscapeLeft",
  portrait_upside_down: "hid.orientUpsideDown",
};

const hidOrientLabel = computed(() => {
  const o = hidStatus.value?.orientation || "auto";
  return t(ORIENT_LABEL_KEYS[o] || "hid.orientAuto");
});

async function cycleHidOrientation() {
  if (!hidStatus.value?.configured || hidOrientSwitching.value) return;
  const order = ["auto", "landscape_right", "landscape_left", "portrait"];
  const cur = hidStatus.value.orientation || "auto";
  const next = order[(order.indexOf(cur) + 1) % order.length];
  hidOrientSwitching.value = true;
  try {
    hidStatus.value = await controlApi.setHidOrientation(props.udid, next);
    pushToast(t("hid.orientSwitched", { orient: t(ORIENT_LABEL_KEYS[next] || "hid.orientAuto") }), "ok");
  } catch (e) {
    pushToast(e?.message || t("errors.generic"), "err");
  } finally {
    hidOrientSwitching.value = false;
  }
}

async function runHidHeal() {
  if (!hidStatus.value?.configured || hidHealing.value) return;
  hidHealing.value = true;
  try {
    const res = await controlApi.hidHeal(props.udid, { full: true, refresh_zoom: true, verify_touch: true });
    if (res?.hid) hidStatus.value = res.hid;
    if (res?.ok) pushToast(t("hid.healOk"), "ok");
    else if (res?.status === "heal_retest_failed") pushToast(t("hid.healRetestFailed"), "err");
    else if (res?.status === "stream_stale") pushToast(t("hid.healStreamStale"), "err");
    else pushToast(t("hid.healWarn"), "err");
  } catch (e) {
    pushToast(e?.message || t("errors.generic"), "err");
  } finally {
    hidHealing.value = false;
  }
}
// May the current user operate this device? Admins bypass; a normal user must
// hold its reservation. Gates auto-connect + the 连接 button so a normal user
// is steered to 占用 first (the ReservationCard) rather than hitting a 403.
const canCtl = computed(() => canControl(props.udid));
const err = ref("");
const connecting = ref(false);
const disconnecting = ref(false);

const showPanels = ref(false); // right control drawer — hidden until "更多" is pressed
const tab = ref("control");
function openQrTab() {
  showPanels.value = true;
  tab.value = "qr";
}
const tabs = computed(() =>
  [
    { key: "control", label: t("control.title") },
    { key: "qr", label: t("qr.tab") },
    { key: "replay", label: t("replay.tab") },
    { key: "automation", label: t("automation.title") },
    { key: "apps", label: t("apps.title") },
    { key: "files", label: t("files.title") },
    { key: "logs", label: t("logs.title") },
  ].filter((tb) => !(isAndroid.value && tb.key === "automation")),
);

const device = computed(() => devices.value.find((d) => d.udid === props.udid));
const isAndroid = computed(() => device.value?.platform === "android");
watch(isAndroid, (and) => {
  if (and && tab.value === "automation") tab.value = "control";
});

async function connectDevice() {
  if (connecting.value) return;
  if (!canCtl.value) {
    // Normal user without this device's reservation — steer them to 占用.
    err.value = t("reservation.reserveToControl");
    return;
  }
  connecting.value = true;
  err.value = "";
  try {
    // Idempotent: re-checks WDA and only brings it up (go-ios tunnel + runwda)
    // if it isn't already answering. DeviceStage auto-starts the stream once
    // `device.connected` flips true.
    await connect(props.udid);
  } catch (e) {
    err.value = e.message || t("detail.connectFailed");
  } finally {
    connecting.value = false;
  }
}

async function disconnectDevice() {
  if (disconnecting.value) return;
  disconnecting.value = true;
  err.value = "";
  try {
    await disconnect(props.udid); // tears down WDA + forwards; stay on this stage
  } catch (e) {
    err.value = e.message || t("detail.disconnectFailed");
  } finally {
    disconnecting.value = false;
  }
}

onMounted(async () => {
  hidPollStopped = false;
  // Connect (auto-launch tunnel + WDA) only when the device was explicitly
  // opened/selected. The default-landing fallback stays idle to avoid eagerly
  // streaming a device nobody asked for (host-side encode is expensive).
  if (props.autoConnect && canCtl.value && !device.value?.connected) connectDevice();
  await loadHidStatus();
  scheduleHidPoll();
});

// Claiming 占用 immediately unlocks & auto-connects the device in one click.
watch(canCtl, (ok, prev) => {
  if (ok && !prev && !device.value?.connected) connectDevice();
});

watch(() => props.udid, async () => {
  closeTaskSwitcher();
  clearHidPoll();
  await loadHidStatus();
  scheduleHidPoll();
});

onUnmounted(() => {
  hidPollStopped = true;
  clearHidPoll();
  closeTaskSwitcher();
});
</script>

<style scoped>
.stage.no-left {
  grid-template-columns: minmax(0, 1fr);
}
.stage.no-left.with-drawer {
  grid-template-columns: minmax(0, 1fr) 360px;
}
/* Control panel — hidden by default; docks as the stage's THIRD column when
   "更多" is pressed (no overlay, no page-shift). The stage simply switches from
   2 to 3 columns and the centered device recenters in the middle. Sticky so it
   stays in view while the page scrolls. */
.panel-drawer {
  position: sticky; top: 16px; align-self: start; min-width: 0;
  max-height: calc(100vh - 110px); display: flex; flex-direction: column;
  background: var(--panel); border: 1px solid var(--border);
  border-radius: 0; box-shadow: var(--shadow); overflow: hidden;
}
.panel-drawer-head { display: flex; align-items: center; gap: 8px; padding: 10px 12px 0; border-bottom: 1px solid var(--border); }
.panel-drawer-head .tabs { flex: 1; min-width: 0; border-bottom: none; }
.panel-drawer-body {
  flex: 1; padding: 14px;
  /* Reserve the vertical scrollbar gutter at all times so switching between a
     tall tab (scrollbar shown) and a short one (hidden) doesn't shift the
     content sideways — that width change was the "jitter". x hidden kills any
     stray horizontal scrollbar. */
  overflow: hidden auto; scrollbar-gutter: stable;
}
.drawer-close { width: 34px; min-height: 34px; padding: 0; flex: 0 0 auto; margin-bottom: 8px; }
.tabs {
  display: flex; gap: 2px; overflow-x: auto; border-bottom: 1px solid var(--border);
  scrollbar-width: none; /* 5 short tabs fit; hide the bar (still swipe-scrollable if cramped) */
}
.tabs::-webkit-scrollbar { display: none; }
.tab {
  min-height: 38px; flex: 1 1 auto; white-space: nowrap; justify-content: center;
  background: transparent; border: none; border-radius: 0;
  color: var(--muted); padding: 8px 10px; font-weight: 500;
  box-shadow: inset 0 -2px 0 transparent;
}
.tab:hover:not(.active) { color: var(--text); background: transparent; }
.tab.active { color: var(--text); font-weight: 650; box-shadow: inset 0 -2px 0 var(--primary); }
.hid-pill { min-height: 22px; padding: 1px 8px; cursor: pointer; font-size: 0.72rem; }
.hid-pill:hover { filter: brightness(1.12); }
</style>
