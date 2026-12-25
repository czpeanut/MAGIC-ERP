// 總表列表單：材料聯想、自動帶入常用值、加工配方建議、即時試算
(function () {
  const form = document.getElementById("line-form");
  if (!form) return;
  const $ = (id) => document.getElementById(id);
  const nameInput = $("material-name"), idInput = $("material-id"), list = $("material-list");
  const info = $("material-info"), category = $("category"), recipe = $("recipe-id");
  const editing = form.dataset.editing === "1";
  const csrf = document.querySelector('meta[name="csrf-token"]').content;
  const FIXED = ["教室_設備暨物品", "教室_共用器材", "教室_補充耗材", "課程_非耗材"];
  let profile = null, items = [], active = -1, timer = null;

  const esc = (s) => String(s ?? "").replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c]));
  const num = (v) => (Number.isInteger(v) ? v : +Number(v).toFixed(4));
  const debounce = (fn, ms) => (...a) => { clearTimeout(timer); timer = setTimeout(() => fn(...a), ms); };
  const getJSON = (url) => fetch(url, { headers: { Accept: "application/json" } }).then((r) => r.json());

  // ---- 材料聯想 ----
  function render() {
    if (!items.length) { list.hidden = true; return; }
    list.innerHTML = items.map((m, i) =>
      `<div class="ac-item${i === active ? " active" : ""}" data-i="${i}">
         <b>${esc(m.name)}</b> <span class="muted">${esc(m.unit)}${m.via ? "・別名：" + esc(m.via) : ""}</span>
         <span class="ac-meta">${m.lessons ? m.lessons + " 堂使用" : "未使用"}・庫存 ${num(m.on_hand)}</span></div>`).join("");
    list.hidden = false;
  }
  const search = debounce(async () => {
    const q = nameInput.value.trim();
    if (!q) { items = []; render(); return; }
    items = await getJSON("/api/materials?q=" + encodeURIComponent(q));
    active = items.length && items[0].score >= 80 ? 0 : -1;  // 完全相符或開頭相符時預先選取
    render();
  }, 150);

  function pick(m) {
    nameInput.value = m.name; idInput.value = m.id;
    items = []; render(); $("new-unit-wrap").hidden = true;
    loadProfile(m.id, !editing);
  }
  nameInput.addEventListener("input", () => { idInput.value = ""; search(); });
  nameInput.addEventListener("keydown", (e) => {
    if (list.hidden) return;
    if (e.key === "ArrowDown") { active = Math.min(active + 1, items.length - 1); render(); e.preventDefault(); }
    else if (e.key === "ArrowUp") { active = Math.max(active - 1, 0); render(); e.preventDefault(); }
    else if (e.key === "Enter" && active >= 0) { pick(items[active]); e.preventDefault(); }
    else if (e.key === "Escape") { items = []; render(); }
  });
  list.addEventListener("mousedown", (e) => {
    const el = e.target.closest(".ac-item");
    if (el) { pick(items[+el.dataset.i]); e.preventDefault(); }
  });
  nameInput.addEventListener("blur", () => setTimeout(async () => {
    items = []; render();
    const name = nameInput.value.trim();
    if (!name || idInput.value) return;
    const r = await getJSON("/api/materials/check?name=" + encodeURIComponent(name));
    if (r.status === "existing") { pick(r); return; }
    // 新材料：要填單位，並提示相似的既有材料
    profile = null; filterRecipes();
    $("new-unit-wrap").hidden = false;
    let html = `<span class="tag warn">新材料</span> 儲存時會建立「${esc(name)}」。`;
    if (r.similar.length) {
      html += " 是不是要用既有的：" + r.similar.map((m, i) =>
        `<a href="#" data-pick="${i}">${esc(m.name)}</a>（${esc(m.unit)}）`).join("、") + "？";
    }
    if (r.process) html += `<div class="muted">品名標示為加工品，儲存後可在此建立加工配方（原料建議：${esc(r.process.raw_name)}）。</div>`;
    info.innerHTML = html; info.hidden = false;
    info.querySelectorAll("[data-pick]").forEach((a) => a.addEventListener("click", (e) => {
      e.preventDefault(); pick(r.similar[+a.dataset.pick]);
    }));
  }, 120));

  // ---- 常用值 ----
  async function loadProfile(id, apply) {
    profile = await getJSON("/api/materials/" + id);
    if (apply) applyTypical();
    filterRecipes();
    showInfo();
    preview();
  }
  function applyTypical() {
    if (!profile) return;
    if (profile.top_category) category.value = profile.top_category;
    if (profile.typical) for (const [k, v] of Object.entries(profile.typical)) form.elements[k].value = num(v);
    if (profile.recipes.length === 1) recipe.value = profile.recipes[0].id;
    updateExtraUnit(); preview(); showInfo();
  }
  function showInfo() {
    if (!profile) { info.hidden = true; return; }
    const cats = Object.entries(profile.categories);
    let html = `單位 <b>${esc(profile.unit)}</b>・庫存 ${num(profile.on_hand)}`;
    html += profile.lessons.length ? `・用於 ${profile.lessons.map(esc).join("、")}` : "・尚未用於其他站-堂";
    if (profile.typical) {
      const t = profile.typical;
      html += `・常用：${esc(profile.top_category)}，${num(t.group_size)} 人一組／單組 ${num(t.per_group)}／單班 ${num(t.per_class)}／多備 ${num(t.extra)}`;
      if (editing) html += ` <button type="button" class="secondary small" id="apply-typical">套用常用值</button>`;
    }
    const chosen = category.value;
    if (cats.length && !profile.categories[chosen]) {
      html += `<div class="warn-text">⚠ 此材料在其他站-堂填的是「${cats.map(([c, n]) => esc(c) + "（" + n + "）").join("、")}」，不是「${esc(chosen)}」。分類會影響數量公式，請確認。</div>`;
    } else if (cats.length > 1) {
      html += `<div class="warn-text">此材料在不同站-堂被填成不同分類：${cats.map(([c, n]) => esc(c) + "（" + n + "）").join("、")}</div>`;
    }
    info.innerHTML = html; info.hidden = false;
    const btn = $("apply-typical");
    if (btn) btn.addEventListener("click", applyTypical);
  }
  category.addEventListener("change", () => { showInfo(); updateExtraUnit(); preview(); });

  // ---- 加工配方：只列此材料的配方；沒有配方但品名像加工品時建議建立 ----
  function filterRecipes() {
    const name = profile ? profile.name : null;
    for (const opt of recipe.options) {
      if (!opt.value) continue;
      opt.hidden = name !== null && opt.dataset.product !== name;
    }
    if (recipe.selectedOptions[0] && recipe.selectedOptions[0].hidden) recipe.value = "";
    const box = $("process-box");
    if (profile && profile.process && !profile.recipes.length) {
      $("pr-title").value = profile.process.title;
      $("pr-raw").value = profile.process.raw_name;
      $("pr-unit").value = profile.process.raw_unit;
      box.hidden = false;
    } else box.hidden = true;
  }
  $("pr-create").addEventListener("click", async () => {
    const res = await fetch("/api/recipes/quick", {
      method: "POST",
      headers: { "Content-Type": "application/json", "X-CSRF-Token": csrf },
      body: JSON.stringify({ product_id: idInput.value, title: $("pr-title").value, raw_name: $("pr-raw").value,
                             qty_per_unit: $("pr-qty").value, raw_unit: $("pr-unit").value }),
    });
    const r = await res.json();
    if (r.error) { alert(r.error); return; }
    const opt = new Option(r.label, r.id, true, true);
    opt.dataset.product = profile.name;
    recipe.add(opt);
    profile.recipes.push({ id: r.id, title: $("pr-title").value });
    $("process-box").hidden = true;
  });

  // ---- 即時試算 ----
  function updateExtraUnit() {
    const f = +form.elements.per_class.value || 0;
    $("extra-unit").textContent = FIXED.includes(category.value) ? "（個數）" : f ? "（班份）" : "（%）";
  }
  let ptimer = null;
  function preview() {
    clearTimeout(ptimer);
    ptimer = setTimeout(async () => {
      const p = new URLSearchParams({ category: category.value, plan_id: $("preview-plan").value });
      for (const k of ["group_size", "per_group", "per_class", "extra"]) p.set(k, form.elements[k].value || 0);
      const r = await getJSON("/api/preview?" + p);
      const unit = profile ? profile.unit : ($("new-unit").value || "");
      if (r.error) { $("preview-qty").innerHTML = `<span class="bad">${esc(r.error)}</span>`; $("preview-formula").textContent = ""; return; }
      $("preview-qty").textContent = `→ 出貨 ${r.rounded} ${unit}`;
      $("preview-formula").textContent = `＝ ${r.formula} ＝ ${r.qty}`;
    }, 200);
  }
  for (const k of ["group_size", "per_group", "per_class", "extra"])
    form.elements[k].addEventListener("input", () => { updateExtraUnit(); preview(); });
  $("preview-plan").addEventListener("change", preview);

  updateExtraUnit(); preview();
  if (idInput.value) loadProfile(idInput.value, false);
})();
