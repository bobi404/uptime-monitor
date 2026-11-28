/* Perilaku kecil di sisi browser. Semua nilai dari server dimasukkan lewat textContent. */
(() => {
  "use strict";

  // HTMX biasanya menyuntikkan <style> inline untuk indikator bawaannya. Halaman ini
  // tidak memakai indikator dan CSP melarang style inline, jadi injeksinya dimatikan.
  htmx.config.includeIndicatorStyles = false;

  // Secara default HTMX tidak menampilkan respons 4xx/5xx. Error validasi formulir
  // (422) berisi formulir yang sudah dicetak ulang beserta pesannya, jadi harus ditampilkan.
  // Respons error lain tidak ditukar: halaman status yang dimuat ulang otomatis tetap
  // mencoba lagi, dan admin diberi tahu lewat pemberitahuan di bawah.
  htmx.config.responseHandling = [
    { code: "204", swap: false },
    { code: "[23]..", swap: true },
    { code: "422", swap: true, error: false },
    { code: "[45]..", swap: false, error: true },
  ];

  document.addEventListener("htmx:responseError", (event) => {
    const status = event.detail.xhr.status;
    const toast = document.createElement("div");
    toast.className = "toast";
    toast.setAttribute("role", "status");
    toast.textContent = `Permintaan gagal (HTTP ${status}). Muat ulang halaman lalu coba lagi.`;
    document.body.append(toast);
    window.setTimeout(() => toast.remove(), 6000);
  });

  // Grafik: garis bantu dan tooltip mengikuti batang yang paling dekat dengan kursor.
  const setupChart = (svg) => {
    const slots = Number(svg.dataset.slots);
    const left = Number(svg.dataset.left);
    const step = Number(svg.dataset.plotWidth) / slots;
    const crosshair = svg.querySelector(".chart__cross");
    const tooltip = svg.closest(".chart").querySelector(".chart__tip");
    const byIndex = new Map(
      Array.from(svg.querySelectorAll(".chart__slot")).map((group) => [
        Number(group.dataset.index),
        group,
      ]),
    );
    let shown = -1;

    const hide = () => {
      shown = -1;
      crosshair.setAttribute("visibility", "hidden");
      tooltip.hidden = true;
    };

    const show = (index, clientX, clientY) => {
      if (index < 0 || index >= slots) {
        hide();
        return;
      }
      if (index !== shown) {
        shown = index;
        const group = byIndex.get(index);
        // Slot tanpa data tidak punya batang: garis tetap ditampilkan, tooltip disembunyikan.
        crosshair.setAttribute("visibility", group ? "visible" : "hidden");
        tooltip.textContent = group ? group.dataset.tip : "";
        tooltip.hidden = !group;
      }
      const bounds = svg.closest(".chart").getBoundingClientRect();
      const x = Math.min(clientX - bounds.left + 12, bounds.width - tooltip.offsetWidth - 8);
      tooltip.style.left = `${Math.max(8, x)}px`;
      tooltip.style.top = `${Math.max(8, clientY - bounds.top - tooltip.offsetHeight - 14)}px`;
    };

    svg.addEventListener("pointermove", (event) => {
      const bounds = svg.getBoundingClientRect();
      const x = event.clientX - bounds.left;
      show(Math.floor((x - left) / step), event.clientX, event.clientY);
    });
    svg.addEventListener("pointerdown", (event) => {
      const bounds = svg.getBoundingClientRect();
      show(Math.floor((event.clientX - bounds.left - left) / step), event.clientX, event.clientY);
    });
    svg.addEventListener("pointerleave", hide);
  };

  document.querySelectorAll(".chart__svg[data-slots]").forEach(setupChart);
})();
