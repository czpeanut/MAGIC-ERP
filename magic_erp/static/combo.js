// 讓 <select class="search"> 可以輸入文字篩選（忽略全半形、空白、底線差異）
(function () {
  const norm = (s) => s.normalize("NFKC").toLowerCase().replace(/[\s_\-－（）()]/g, "");
  document.querySelectorAll("select.search").forEach((sel) => {
    const box = document.createElement("input");
    box.type = "search"; box.placeholder = "輸入文字篩選"; box.className = "select-filter";
    sel.parentNode.insertBefore(box, sel);
    box.addEventListener("input", () => {
      const q = norm(box.value);
      let first = null;
      for (const opt of sel.options) {
        const hit = !q || norm(opt.text).includes(q);
        opt.hidden = !hit;
        if (hit && !first && opt.value) first = opt;
      }
      if (first && q) sel.value = first.value;
    });
  });
})();
