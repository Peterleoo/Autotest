// 前端通用公共工具：HTML 安全转义与轻量 JSON Fetch 封装
(function (global) {
    "use strict";

    function escapeHtml(str) {
        return String(str ?? "")
            .replace(/&/g, "&amp;")
            .replace(/</g, "&lt;")
            .replace(/>/g, "&gt;")
            .replace(/"/g, "&quot;")
            .replace(/'/g, "&#039;");
    }

    async function apiFetchJson(url, options) {
        const res = await fetch(url, options);
        const text = await res.text();
        let data = null;
        try {
            data = text ? JSON.parse(text) : {};
        } catch (e) {
            data = { raw: text };
        }
        if (!res.ok) {
            const msg = (data && (data.detail || data.message || data.error)) || `HTTP ${res.status}`;
            const err = new Error(msg);
            err.status = res.status;
            err.data = data;
            throw err;
        }
        return data;
    }

    global.escapeHtml = escapeHtml;
    global.apiFetchJson = apiFetchJson;
})(window);
