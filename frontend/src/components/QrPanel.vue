<template>
  <div ref="panelEl" class="card qr-panel">
    <div class="row between" style="align-items: center">
      <strong>{{ t("qr.title") }}</strong>
      <button v-if="previewUrl || decodedText" type="button" class="qr-link-btn" @click="clearImage">
        {{ t("qr.clear") }}
      </button>
    </div>

    <div
      class="qr-drop"
      :class="{ dragging: dragActive, hasimg: !!previewUrl }"
      tabindex="0"
      @click="pickFile"
      @dragenter.prevent="dragActive = true"
      @dragover.prevent="dragActive = true"
      @dragleave.prevent="dragActive = false"
      @drop.prevent="onDrop"
    >
      <input
        ref="fileInputEl"
        type="file"
        accept="image/*"
        style="display: none"
        @change="onFilePicked"
      />
      <template v-if="previewUrl">
        <img :src="previewUrl" alt="QR preview" class="qr-preview" />
      </template>
      <template v-else>
        <svg class="qr-drop-icon" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round">
          <rect x="3" y="3" width="7" height="7" rx="1" />
          <rect x="14" y="3" width="7" height="7" rx="1" />
          <rect x="3" y="14" width="7" height="7" rx="1" />
          <path d="M14 14h3v3h-3zM20 14v3M14 20h6M20 19v1" />
        </svg>
        <span class="muted qr-drop-text">{{ t("qr.dropHint") }}</span>
      </template>
    </div>

    <div class="block">
      <div class="row" style="gap: 6px">
        <input
          v-model="textInput"
          style="flex: 1; min-width: 0"
          :placeholder="t('qr.textPlaceholder')"
          @keyup.enter="generateFromText"
        />
        <button type="button" :disabled="!textInput.trim()" @click="generateFromText">
          {{ t("qr.generateBtn") }}
        </button>
      </div>
    </div>

    <div v-if="previewUrl" class="qr-decoded">
      <template v-if="decodedText">
        <label class="muted" style="font-size: 0.72rem">{{ t("qr.decodedLabel") }}</label>
        <div class="qr-decoded-box mono">{{ decodedText }}</div>
        <div class="row wrap" style="gap: 6px; margin-top: 6px">
          <button
            v-if="decodedIsUrl"
            type="button"
            class="primary"
            :disabled="busy"
            @click="openTargetUrl(decodedText)"
          >
            {{ t("qr.openUrlBtn") }}
          </button>
          <button type="button" :disabled="busy" @click="copyDecodedToDevice(decodedText)">
            {{ t("qr.copyTextBtn") }}
          </button>
        </div>
      </template>
      <span v-else class="muted" style="font-size: 0.72rem">{{ t("qr.unreadableHint") }}</span>
    </div>
    <div v-else-if="directUrlCandidate" class="row wrap" style="gap: 6px">
      <button type="button" :disabled="busy" @click="openTargetUrl(directUrlCandidate)">
        {{ t("qr.openUrlBtn") }}
      </button>
    </div>

    <div class="block">
      <template v-if="isAndroid">
        <button
          type="button"
          class="primary qr-push-btn"
          :disabled="!imageBlob || busy"
          @click="pushToDevice"
        >
          {{ t("qr.pushAndroidBtn") }}
        </button>
      </template>
      <template v-else>
        <label class="muted">{{ t("qr.iosModeLabel") }}</label>
        <div class="qr-seg">
          <button
            type="button"
            class="qr-seg-btn"
            :class="{ active: iosMode === 'safari' }"
            @click="setIosMode('safari')"
          >
            {{ t("qr.iosSafari") }}
          </button>
          <button
            type="button"
            class="qr-seg-btn"
            :class="{ active: iosMode === 'shortcut' }"
            @click="setIosMode('shortcut')"
          >
            {{ t("qr.iosShortcut") }}
          </button>
          <button
            type="button"
            class="qr-seg-btn"
            :class="{ active: iosMode === 'clipboard' }"
            @click="setIosMode('clipboard')"
          >
            {{ t("qr.iosClipboard") }}
          </button>
        </div>

        <div v-if="iosMode === 'shortcut'" class="qr-shortcut-box">
          <div class="row" style="gap: 6px; align-items: center">
            <label class="muted" style="font-size: 0.72rem; white-space: nowrap">{{ t("qr.shortcutNameLabel") }}</label>
            <input v-model="shortcutName" style="flex: 1; min-width: 0" />
          </div>
          <details class="qr-guide">
            <summary class="muted">{{ t("qr.shortcutGuideTitle") }}</summary>
            <p class="muted">{{ t("qr.shortcutGuideStep1") }}</p>
            <p class="muted">{{ t("qr.shortcutGuideStep2") }}</p>
          </details>
        </div>

        <button
          type="button"
          class="primary qr-push-btn"
          :disabled="!imageBlob || busy"
          @click="pushToDevice"
        >
          {{ iosPushLabel }}
        </button>
      </template>
    </div>

    <div class="block">
      <label class="muted">{{ t("qr.appsLabel") }}</label>
      <div class="qr-apps-grid">
        <button
          v-for="appItem in targetApps"
          :key="appItem.key"
          type="button"
          :disabled="busy"
          @click="launchTargetApp(appItem)"
        >
          {{ t(appItem.labelKey) }}
        </button>
      </div>
    </div>

    <p v-if="err" class="banner err">{{ err }}</p>
  </div>
</template>

<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from "vue";
import jsQR from "jsqr";
import QRCode from "qrcode";
import { controlApi } from "../api/control";
import { qrApi } from "../api/qr";
import { useDevices } from "../composables/useDevices";
import { useToast } from "../composables/useToast";
import { useUiI18n } from "../composables/useUiI18n";

const props = defineProps({
  udid: { type: String, required: true },
  active: { type: Boolean, default: true },
});

const { t } = useUiI18n();
const { push: toast } = useToast();
const { devices } = useDevices();

const isAndroid = computed(() => devices.value.find((d) => d.udid === props.udid)?.platform === "android");

const IOS_MODE_KEY = "umh.qr.iosMode";
const SHORTCUT_KEY = "umh.qr.shortcutName";
const URL_SCHEME_RE = /^[a-zA-Z][a-zA-Z0-9+.-]*:\/\//;

const panelEl = ref(null);
const fileInputEl = ref(null);
const dragActive = ref(false);
const busy = ref(false);
const err = ref("");

const imageBlob = ref(null);
const previewUrl = ref("");
const decodedText = ref("");
const textInput = ref("");

const iosMode = ref(_loadStorage(IOS_MODE_KEY, "safari"));
const shortcutName = ref(_loadStorage(SHORTCUT_KEY, "SaveQR"));

function _loadStorage(key, fallback) {
  try {
    return localStorage.getItem(key) || fallback;
  } catch {
    return fallback;
  }
}

function setIosMode(mode) {
  iosMode.value = mode;
  try {
    localStorage.setItem(IOS_MODE_KEY, mode);
  } catch {
    /* ignore */
  }
}

watch(shortcutName, (val) => {
  try {
    localStorage.setItem(SHORTCUT_KEY, val);
  } catch {
    /* ignore */
  }
});

const decodedIsUrl = computed(() => URL_SCHEME_RE.test((decodedText.value || "").trim()));
const directUrlCandidate = computed(() => {
  const s = (textInput.value || "").trim();
  return URL_SCHEME_RE.test(s) ? s : "";
});

const iosPushLabel = computed(() => {
  if (iosMode.value === "shortcut") return t("qr.pushIosShortcutBtn");
  if (iosMode.value === "clipboard") return t("qr.pushIosClipboardBtn");
  return t("qr.pushIosSafariBtn");
});

const targetApps = computed(() =>
  isAndroid.value
    ? [
        { key: "wechat", labelKey: "qr.appWechat", bundleId: "com.tencent.mm" },
        { key: "douyin", labelKey: "qr.appDouyin", bundleId: "com.ss.android.ugc.aweme" },
        { key: "xhs", labelKey: "qr.appXhs", bundleId: "com.xingin.xhs" },
        { key: "kuaishou", labelKey: "qr.appKuaishou", bundleId: "com.smile.gifmaker" },
      ]
    : [
        { key: "wechat", labelKey: "qr.appWechat", bundleId: "com.tencent.xin" },
        { key: "douyin", labelKey: "qr.appDouyin", bundleId: "com.ss.iphone.ugc.Aweme" },
        { key: "xhs", labelKey: "qr.appXhs", bundleId: "com.xingin.discover" },
        { key: "kuaishou", labelKey: "qr.appKuaishou", bundleId: "com.jiangjia.gif" },
      ],
);

function clearImage() {
  if (previewUrl.value && previewUrl.value.startsWith("blob:")) {
    URL.revokeObjectURL(previewUrl.value);
  }
  previewUrl.value = "";
  imageBlob.value = null;
  decodedText.value = "";
  err.value = "";
}

function pickFile() {
  fileInputEl.value?.click();
}

function onFilePicked(ev) {
  const file = ev.target?.files?.[0];
  if (ev.target) ev.target.value = "";
  if (file) loadImageFile(file);
}

function onDrop(ev) {
  dragActive.value = false;
  const file = ev.dataTransfer?.files?.[0];
  if (file) loadImageFile(file);
}

async function decodeImageElement(img) {
  const trySize = (w, h) => {
    const canvas = document.createElement("canvas");
    canvas.width = w;
    canvas.height = h;
    const ctx = canvas.getContext("2d", { willReadFrequently: true });
    if (!ctx) return "";
    ctx.drawImage(img, 0, 0, w, h);
    const imgData = ctx.getImageData(0, 0, w, h);
    const res = jsQR(imgData.data, w, h, { inversionAttempts: "attemptBoth" });
    return res?.data || "";
  };

  const w = img.naturalWidth || img.width || 0;
  const h = img.naturalHeight || img.height || 0;
  if (!w || !h) return "";

  const direct = trySize(w, h);
  if (direct) return direct;

  const maxSide = Math.max(w, h);
  if (maxSide > 1200) {
    const scale = 1200 / maxSide;
    return trySize(Math.max(1, Math.round(w * scale)), Math.max(1, Math.round(h * scale)));
  }
  return "";
}

async function loadImageFile(file) {
  err.value = "";
  const url = URL.createObjectURL(file);
  if (previewUrl.value && previewUrl.value.startsWith("blob:")) {
    URL.revokeObjectURL(previewUrl.value);
  }
  previewUrl.value = url;
  imageBlob.value = file;
  decodedText.value = "";

  try {
    const img = await new Promise((resolve, reject) => {
      const el = new Image();
      el.onload = () => resolve(el);
      el.onerror = () => reject(new Error("Failed to decode image"));
      el.src = url;
    });
    const decoded = await decodeImageElement(img);
    decodedText.value = decoded;
    if (decoded && !textInput.value.trim()) {
      textInput.value = decoded;
    }
  } catch (e) {
    err.value = e?.message || t("errors.generic");
  }
}

async function generateFromText() {
  const text = (textInput.value || "").trim();
  if (!text) return;
  err.value = "";
  try {
    const dataUrl = await QRCode.toDataURL(text, { width: 512, margin: 2 });
    const res = await fetch(dataUrl);
    const blob = await res.blob();
    if (previewUrl.value && previewUrl.value.startsWith("blob:")) {
      URL.revokeObjectURL(previewUrl.value);
    }
    previewUrl.value = dataUrl;
    imageBlob.value = blob;
    decodedText.value = text;
  } catch (e) {
    err.value = e?.message || t("errors.generic");
  }
}

async function pushToDevice() {
  if (!imageBlob.value) {
    err.value = t("qr.needImageOrUrl");
    return;
  }
  busy.value = true;
  err.value = "";
  try {
    if (!isAndroid.value && iosMode.value === "clipboard") {
      await qrApi.clipboardImage(props.udid, imageBlob.value);
      toast(t("qr.pushedIosClipboardToast"));
    } else {
      const res = await qrApi.pushAlbum(props.udid, imageBlob.value, {
        iosMode: iosMode.value,
        shortcutName: (shortcutName.value || "SaveQR").trim() || "SaveQR",
      });
      if (res?.platform === "android") {
        toast(t("qr.pushedAndroidToast"));
      } else if (res?.mode === "shortcut") {
        toast(t("qr.pushedIosShortcutToast"));
      } else {
        toast(t("qr.pushedIosSafariToast"));
      }
    }
  } catch (e) {
    err.value = e?.message || t("errors.generic");
  } finally {
    busy.value = false;
  }
}

async function openTargetUrl(rawUrl) {
  const url = (rawUrl || "").trim();
  if (!URL_SCHEME_RE.test(url)) {
    err.value = t("qr.needValidUrl");
    return;
  }
  busy.value = true;
  err.value = "";
  try {
    await qrApi.openUrl(props.udid, url);
    toast(t("qr.openedUrlToast"));
  } catch (e) {
    err.value = e?.message || t("errors.generic");
  } finally {
    busy.value = false;
  }
}

async function copyDecodedToDevice(text) {
  if (!text) return;
  busy.value = true;
  err.value = "";
  try {
    await controlApi.setClipboard(props.udid, text);
    toast(t("qr.copiedTextToast"));
  } catch (e) {
    err.value = e?.message || t("errors.generic");
  } finally {
    busy.value = false;
  }
}

async function launchTargetApp(appItem) {
  busy.value = true;
  err.value = "";
  try {
    await controlApi.launch(props.udid, appItem.bundleId);
    toast(t("qr.launchedAppToast", { app: t(appItem.labelKey) }));
  } catch (e) {
    err.value = e?.message || t("errors.generic");
  } finally {
    busy.value = false;
  }
}

function onWindowPaste(ev) {
  if (!props.active) return;
  const cd = ev.clipboardData;
  if (!cd) return;

  // Always capture pasted images when QR panel is active
  const items = Array.from(cd.items || []);
  const imgItem = items.find((it) => it.kind === "file" && it.type.startsWith("image/"));
  if (imgItem) {
    const file = imgItem.getAsFile();
    if (file) {
      ev.preventDefault();
      ev.stopPropagation();
      loadImageFile(file);
      return;
    }
  }

  // Let normal text paste work inside text inputs unless focus is specifically on the drop zone
  const target = ev.target;
  const tag = target?.tagName;
  const isEditable = tag === "INPUT" || tag === "TEXTAREA" || target?.isContentEditable;
  if (isEditable) return;

  const text = (cd.getData("text/plain") || "").trim();
  if (text && panelEl.value?.contains(target)) {
    ev.preventDefault();
    ev.stopPropagation();
    textInput.value = text;
    generateFromText();
  }
}

onMounted(() => window.addEventListener("paste", onWindowPaste, true));
onUnmounted(() => {
  window.removeEventListener("paste", onWindowPaste, true);
  if (previewUrl.value && previewUrl.value.startsWith("blob:")) {
    URL.revokeObjectURL(previewUrl.value);
  }
});
</script>

<style scoped>
.qr-panel { display: flex; flex-direction: column; gap: 10px; }
.block { display: flex; flex-direction: column; gap: 6px; padding-top: 8px; border-top: 1px solid var(--border); }
.qr-link-btn {
  min-height: 24px;
  height: 24px;
  padding: 0 8px;
  font-size: 0.72rem;
}
.qr-drop {
  border: 1px dashed var(--border);
  background: var(--surface-2);
  padding: 14px 10px;
  min-height: 110px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
  gap: 8px;
  text-align: center;
  cursor: pointer;
  outline: none;
  transition: border-color 0.15s ease, background 0.15s ease;
}
.qr-drop:hover,
.qr-drop:focus,
.qr-drop.dragging {
  border-color: var(--primary);
  background: color-mix(in srgb, var(--primary) 8%, var(--surface-2));
}
.qr-drop.hasimg {
  padding: 8px;
  background: var(--bg);
}
.qr-drop-icon {
  width: 28px;
  height: 28px;
  color: var(--muted);
}
.qr-drop-text {
  font-size: 0.74rem;
  line-height: 1.4;
}
.qr-preview {
  max-width: 100%;
  max-height: 180px;
  object-fit: contain;
  border: 1px solid var(--border);
  background: #fff;
}
.qr-decoded {
  display: flex;
  flex-direction: column;
  gap: 4px;
}
.qr-decoded-box {
  font-size: 0.72rem;
  padding: 6px 8px;
  background: var(--surface-2);
  border: 1px solid var(--border);
  word-break: break-all;
  max-height: 90px;
  overflow: auto;
  user-select: text;
}
.qr-seg {
  display: grid;
  grid-template-columns: repeat(3, minmax(0, 1fr));
  gap: 4px;
}
.qr-seg-btn {
  font-size: 0.7rem;
  padding: 6px 4px;
  line-height: 1.2;
  white-space: normal;
  text-align: center;
}
.qr-seg-btn.active {
  border-color: var(--primary);
  color: var(--primary-2);
  background: color-mix(in srgb, var(--primary) 14%, transparent);
  font-weight: 600;
}
.qr-shortcut-box {
  display: flex;
  flex-direction: column;
  gap: 6px;
  padding: 6px 8px;
  background: var(--surface-2);
  border: 1px solid var(--border);
}
.qr-guide summary {
  font-size: 0.72rem;
  cursor: pointer;
}
.qr-guide p {
  font-size: 0.7rem;
  margin: 4px 0 0;
  line-height: 1.4;
}
.qr-push-btn {
  width: 100%;
}
.qr-apps-grid {
  display: grid;
  grid-template-columns: repeat(4, minmax(0, 1fr));
  gap: 6px;
}
.qr-apps-grid button {
  padding: 6px 4px;
  font-size: 0.74rem;
}
</style>
