// Looks up other sellers' prices on MercadoLibre's search page, in a
// mercadolibre.com.co tab of the owner's own Chrome. See
// backend/app/services/market_check.py for why it runs there.
//
// Paste with the export's items in place of ITEMS:
//   [[query, model_key, min_price, our_name], ...]
// It runs in the background, one search at a time; read progress from
// window.__mc.done and results from window.__mc.out, one
// "index:cheapest:matches" entry per item. matches -1 = the page did
// not load (unknown, not "no competitors").
(async (items) => {
  const ACCESSORY =
    /\b(funda|estuche|case|protector|repuesto|almohadillas?|control remoto|soporte|cable|compatible|correa|pelicula|vidrio|adhesivo|skin|filtro|bolsa|tapa|mueble)\b/i;
  const NOT_COMPARABLE = /(internacional|usado|reacondicionado|exhibici|open box)/i;
  const compact = (s) =>
    s.normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLowerCase().replace(/[^a-z0-9]/g, '');
  const plain = (s) => s.normalize('NFKD').replace(/[\u0300-\u036f]/g, '').toLowerCase();
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  window.__mc = { total: items.length, done: 0, out: [], rows: [] };

  const load = (query) =>
    new Promise((resolve) => {
      const frame = document.createElement('iframe');
      frame.style.display = 'none';
      frame.src =
        'https://listado.mercadolibre.com.co/' +
        encodeURIComponent(query.trim().replace(/\s+/g, '-')) +
        '_NoIndex_True';
      const timer = setTimeout(() => finish(null), 25000);
      const finish = (cards) => {
        clearTimeout(timer);
        frame.remove();
        resolve(cards);
      };
      frame.onload = () =>
        setTimeout(() => {
          try {
            const doc = frame.contentDocument;
            const cards = [...doc.querySelectorAll('.poly-card')];
            const empty = /no hay publicaciones que coincidan/i.test(doc.body.innerText);
            if (!cards.length && !empty) return finish(null);
            finish(
              cards.map((c) => ({
                title: (c.querySelector('.poly-component__title') || c).innerText.split('\n')[0],
                text: c.innerText,
                price: Number(
                  (
                    (c.querySelector('.poly-price__current .andes-money-amount__fraction') ||
                      c.querySelector('.andes-money-amount__fraction') || { innerText: '' })
                      .innerText
                  ).replace(/\D/g, ''),
                ),
              })),
            );
          } catch (e) {
            finish(null);
          }
        }, 1500);
      document.body.appendChild(frame);
    });

  for (let i = 0; i < items.length; i++) {
    const [query, key, minPrice, ourName] = items[i];
    let cards = await load(query);
    if (cards === null) {
      await sleep(4000);
      cards = await load(query);
    }
    if (cards === null) {
      window.__mc.out.push(`${i}:0:-1`);
    } else {
      const ours = plain(ourName || '');
      const same = cards.filter((c) => {
        const bad = (plain(c.title).match(ACCESSORY) || [])[0];
        return (
          c.price >= minPrice &&
          compact(c.title).includes(key) &&
          !NOT_COMPARABLE.test(c.text) &&
          !(bad && !ours.includes(bad))
        );
      });
      const cheapest = same.length ? Math.min(...same.map((c) => c.price)) : 0;
      window.__mc.out.push(`${i}:${cheapest}:${same.length}`);
      const best = same.find((c) => c.price === cheapest);
      window.__mc.rows.push([i, cheapest, best ? best.title.slice(0, 60) : '']);
    }
    window.__mc.done = i + 1;
    await sleep(800);
  }
})(ITEMS);
