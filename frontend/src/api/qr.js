import { http } from "./http";

const base = (udid) => `/api/devices/${encodeURIComponent(udid)}`;

export const qrApi = {
  pushAlbum: (udid, fileOrBlob, { iosMode = "safari", shortcutName = "SaveQR" } = {}) => {
    const fd = new FormData();
    fd.append("file", fileOrBlob, fileOrBlob?.name || "qr.png");
    if (iosMode) fd.append("ios_mode", iosMode);
    if (shortcutName) fd.append("shortcut_name", shortcutName);
    return http.postForm(`${base(udid)}/qr/push-album`, fd);
  },
  clipboardImage: (udid, fileOrBlob) => {
    const fd = new FormData();
    fd.append("file", fileOrBlob, fileOrBlob?.name || "qr.png");
    return http.postForm(`${base(udid)}/qr/clipboard-image`, fd);
  },
  openUrl: (udid, url) => http.post(`${base(udid)}/qr/open-url`, { url }),
};
