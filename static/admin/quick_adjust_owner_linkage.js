(function () {
  function init() {
    const owner = document.getElementById('id_owner');
    const product = document.getElementById('id_product');
    if (!owner || !product?.dataset.sourceUrl) return;

    const error = document.getElementById('adjust-load-error');
    const pack = document.getElementById('pack-uom');
    const boxes = document.getElementById('box-qty');
    const units = document.getElementById('base-qty');
    const total = document.getElementById('total-qty');
    const base = document.getElementById('base-uom');
    const outbound = document.getElementById('id_qty_out');
    const submit = product.form.querySelector('[type="submit"]');
    let currentRequest;

    function showError(message) {
      error.textContent = message;
      error.hidden = !message;
    }

    function calculateTotal() {
      const factor = Number(pack.selectedOptions[0]?.dataset.packQty || 0);
      const quantity = Number(boxes.value) * factor + Number(units.value);
      total.value = quantity.toFixed(3);
    }

    function resetUnits() {
      if (!pack) return;
      pack.replaceChildren(new Option('无包装', ''));
      pack.disabled = boxes.disabled = true;
      base.textContent = '';
      total.value = '';
    }

    function clearSelection() {
      currentRequest?.abort();
      showError('');
      submit.disabled = false;
      if (outbound) outbound.value = '';
      if (pack) boxes.value = units.value = '0';
    }

    async function load(url, render, failure) {
      const request = new AbortController();
      currentRequest = request;
      submit.disabled = true;
      try {
        const response = await fetch(url, { signal: request.signal, credentials: 'same-origin' });
        if (!response.ok) throw new Error();
        const data = await response.json();
        if (request.signal.aborted) return;
        render(data);
        submit.disabled = false;
      } catch {
        if (!request.signal.aborted) showError(failure);
      }
    }

    function loadUnits(selected) {
      resetUnits();
      if (!product.value) return;
      const url = pack.dataset.detailsUrl.replace(/0\/$/, product.value + '/');
      load(url, data => {
        base.textContent = data.base_uom;
        if (data.pack_uoms.length) {
          pack.replaceChildren();
          data.pack_uoms.forEach(item => {
            const option = new Option(`1 ${item.uom} = ${item.pack_qty} ${data.base_uom}`, item.package_id);
            option.dataset.packQty = item.pack_qty;
            pack.add(option);
          });
          if (selected) pack.value = selected;
          pack.disabled = boxes.disabled = false;
        }
        calculateTotal();
      }, '商品单位加载失败，请重新选择商品。');
    }

    owner.addEventListener('change', () => {
      clearSelection();
      product.replaceChildren(new Option('---------', ''));
      resetUnits();
      if (!owner.value) return;
      const url = product.dataset.sourceUrl + '?owner=' + encodeURIComponent(owner.value);
      load(url, data => {
        data.results.forEach(item => product.add(new Option(item.text, item.id)));
      }, '商品列表加载失败，请重新选择货主。');
    });

    product.addEventListener('change', () => {
      clearSelection();
      if (pack) loadUnits('');
    });
    product.form.addEventListener('submit', event => {
      if (submit.disabled) event.preventDefault();
      else submit.disabled = true;
    });
    window.addEventListener('pageshow', event => {
      if (event.persisted) submit.disabled = false;
    });

    if (pack) {
      pack.addEventListener('change', calculateTotal);
      boxes.addEventListener('input', calculateTotal);
      units.addEventListener('input', calculateTotal);
      loadUnits(pack.dataset.selected);
    }
  }

  if (document.readyState === 'loading') document.addEventListener('DOMContentLoaded', init);
  else init();
})();
