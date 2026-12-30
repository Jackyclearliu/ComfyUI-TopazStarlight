import { app } from "../../../scripts/app.js";
import { api } from "../../../scripts/api.js";

// 批量节点的「浏览文件夹…」按钮 + 浏览器内目录选择器。
//
// 为什么不用系统文件夹对话框：节点可能通过局域网访问，系统对话框会弹在
// 服务器那台机器上。这里改成纯前端弹层 + GET /topaz/ls 列目录，任何客户端
// 都能用，而且只显示目录和视频数量，不暴露文件内容。
//
// 注意：按钮插在 widgets 末尾而不是紧跟输入框。widgets_values 是按索引
// 序列化的，插在中间会让已保存工作流的参数整体错位；追加在末尾对旧工作流
// 完全无影响。

const TARGETS = {
  TopazBatchSuperRes: "源文件夹",
  TopazBatchInterp: "输入文件夹",
};

const CSS = {
  overlay: "position:fixed;inset:0;z-index:10000;background:rgba(0,0,0,.45);" +
           "display:flex;align-items:center;justify-content:center;",
  panel: "width:min(680px,92vw);height:min(560px,82vh);display:flex;flex-direction:column;" +
         "background:var(--interface-panel-surface,#1e1e1e);color:var(--fg-color,#ddd);" +
         "border:1px solid var(--interface-stroke,#444);border-radius:10px;" +
         "box-shadow:0 16px 48px rgba(0,0,0,.45);font:13px/1.5 system-ui,'Microsoft YaHei',sans-serif;" +
         "overflow:hidden;",
  header: "display:flex;align-items:center;justify-content:space-between;" +
          "padding:10px 14px;border-bottom:1px solid var(--interface-stroke,#444);font-weight:600;",
  pathbar: "display:flex;gap:6px;padding:8px 12px;border-bottom:1px solid var(--interface-stroke,#444);",
  input: "flex:1;min-width:0;padding:5px 8px;border-radius:6px;border:1px solid var(--interface-stroke,#555);" +
         "background:var(--content-bg,#2a2a2a);color:var(--fg-color,#ddd);outline:none;",
  btn: "padding:5px 10px;border-radius:6px;border:1px solid var(--interface-stroke,#555);" +
       "background:transparent;color:var(--fg-color,#ddd);cursor:pointer;white-space:nowrap;",
  list: "flex:1;overflow:auto;padding:6px 8px;",
  row: "display:flex;align-items:center;gap:8px;padding:5px 8px;border-radius:6px;cursor:pointer;" +
       "user-select:none;",
  name: "flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;",
  meta: "opacity:.55;font-size:12px;white-space:nowrap;",
  footer: "display:flex;align-items:center;gap:10px;padding:10px 14px;" +
          "border-top:1px solid var(--interface-stroke,#444);",
  hint: "flex:1;opacity:.6;font-size:12px;",
  primary: "padding:6px 14px;border-radius:6px;border:1px solid var(--p-primary-color,#4a7dff);" +
           "background:var(--p-primary-color,#4a7dff);color:#fff;cursor:pointer;font-weight:600;",
};

function el(tag, style, text) {
  const d = document.createElement(tag);
  if (style) d.style.cssText = style;
  if (text != null) d.textContent = text;
  return d;
}

function closeOverlay(ov) {
  if (ov && ov.parentNode) ov.parentNode.removeChild(ov);
}

async function fetchDir(path) {
  const q = path ? `?path=${encodeURIComponent(path)}` : "";
  const r = await api.fetchApi(`/topaz/ls${q}`);
  const data = await r.json();
  if (!r.ok || data.error) throw new Error(data.error || `HTTP ${r.status}`);
  return data;
}

function openPicker(node, widget) {
  const existing = document.querySelector(".topaz-fs-overlay");
  if (existing) closeOverlay(existing);

  const ov = el("div", CSS.overlay);
  ov.className = "topaz-fs-overlay";

  const panel = el("div", CSS.panel);
  ov.appendChild(panel);

  const header = el("div", CSS.header);
  header.appendChild(el("span", null, `选择文件夹 — ${widget.name}`));
  const closeBtn = el("button", CSS.btn, "×");
  closeBtn.title = "关闭 (Esc)";
  header.appendChild(closeBtn);
  panel.appendChild(header);

  const bar = el("div", CSS.pathbar);
  const upBtn = el("button", CSS.btn, "上一级");
  const pathInput = el("input", CSS.input);
  pathInput.spellcheck = false;
  const goBtn = el("button", CSS.btn, "转到");
  bar.append(upBtn, pathInput, goBtn);
  panel.appendChild(bar);

  const list = el("div", CSS.list);
  panel.appendChild(list);

  const footer = el("div", CSS.footer);
  const hint = el("span", CSS.hint, "");
  const pickBtn = el("button", CSS.primary, "使用此文件夹");
  footer.append(hint, pickBtn);
  panel.appendChild(footer);

  let current = null;

  async function load(path) {
    list.textContent = "";
    list.appendChild(el("div", "padding:10px;opacity:.6;", "读取中…"));
    let data;
    try {
      data = await fetchDir(path);
    } catch (e) {
      list.textContent = "";
      list.appendChild(el("div", "padding:10px;color:var(--error-text,#f66);",
                          `读取失败：${e.message}`));
      return;
    }
    current = data;
    pathInput.value = data.path || "";
    upBtn.disabled = !data.parent;
    upBtn.style.opacity = data.parent ? "1" : ".4";
    hint.textContent = `本目录 ${data.videos} 个视频`;

    list.textContent = "";

    // 盘符：只在到达驱动器根（没有上一级）时显示
    if (!data.parent && data.drives && data.drives.length) {
      const driveRow = el("div", CSS.row);
      driveRow.style.flexWrap = "wrap";
      for (const d of data.drives) {
        const chip = el("span", CSS.btn, d);
        chip.style.padding = "2px 8px";
        chip.onclick = () => load(d);
        driveRow.appendChild(chip);
      }
      list.appendChild(driveRow);
    }

    if (!data.dirs.length) {
      list.appendChild(el("div", "padding:10px;opacity:.55;",
                          data.parent ? "（没有子文件夹）" : "（没有子文件夹，可直接使用此文件夹）"));
      return;
    }

    for (const d of data.dirs) {
      const row = el("div", CSS.row);
      row.dataset.path = d.path;
      const icon = el("span", null, "▸");
      icon.style.opacity = ".45";
      const name = el("span", CSS.name, d.name + "\\");
      const parts = [];
      if (d.videos) parts.push(`${d.videos} 个视频`);
      if (d.subdirs) parts.push(`${d.subdirs} 子目录`);
      const meta = el("span", CSS.meta, parts.join(" · ") || "空");
      row.append(icon, name, meta);
      row.onmouseenter = () => { row.style.background = "color-mix(in srgb, var(--fg-color,#fff) 8%, transparent)"; };
      row.onmouseleave = () => { row.style.background = "transparent"; };
      row.onclick = () => load(d.path);
      list.appendChild(row);
    }
  }

  pickBtn.onclick = () => {
    if (!current || !current.path) return;
    widget.value = current.path;
    try { widget.callback?.(current.path); } catch (e) { console.warn(e); }
    try {
      node.setDirtyCanvas?.(true, true);
      app.graph?.setDirtyCanvas?.(true, true);
      app.graph?.change?.();
    } catch (e) { /* ignore */ }
    closeOverlay(ov);
  };

  upBtn.onclick = () => { if (current && current.parent) load(current.parent); };
  goBtn.onclick = () => load(pathInput.value.trim());
  pathInput.onkeydown = (e) => {
    if (e.key === "Enter") { e.preventDefault(); load(pathInput.value.trim()); }
    e.stopPropagation();
  };
  closeBtn.onclick = () => closeOverlay(ov);
  ov.onclick = (e) => { if (e.target === ov) closeOverlay(ov); };
  const onKey = (e) => {
    if (e.key === "Escape") { closeOverlay(ov); document.removeEventListener("keydown", onKey, true); }
  };
  document.addEventListener("keydown", onKey, true);

  document.body.appendChild(ov);
  load(String(widget.value || "").trim());
}

function addBrowseButton(node, fieldName) {
  const target = node.widgets?.find((w) => w.name === fieldName);
  if (!target || node.__topazBrowseAdded) return;
  node.__topazBrowseAdded = true;

  const btn = node.addWidget("button", `浏览${fieldName}…`, null, () => {
    openPicker(node, target);
  });
  if (!btn) return;
  btn.serialize = false; // 不参与 widgets_values，避免影响已保存工作流

  // 让节点高度跟上新加的控件行
  try {
    const sz = node.computeSize?.();
    if (sz && Number.isFinite(sz[1])) node.setSize?.([node.size[0], sz[1]]);
    node.setDirtyCanvas?.(true, true);
  } catch (e) { /* ignore */ }
}

app.registerExtension({
  name: "TopazStarlight.BatchBrowse",
  async beforeRegisterNodeDef(nodeType, nodeData) {
    const fieldName = TARGETS[nodeData.name];
    if (!fieldName) return;
    const orig = nodeType.prototype.onNodeCreated;
    nodeType.prototype.onNodeCreated = function () {
      const r = orig?.apply(this, arguments);
      addBrowseButton(this, fieldName);
      return r;
    };
  },
});
