// Looks up other sellers' prices on MercadoLibre's search page, in a
// mercadolibre.com.co tab of the owner's own Chrome. See
// backend/app/services/market_check.py for why it runs there.
//
// Paste with the export's items in place of ITEMS:
//   [[query, model_key, min_price, our_name, our_item_ids], ...]
// our_item_ids: our own listings of the product, left out of the results.
// It runs in the background, three searches at a time; read progress from
// window.__mc.done and results from window.__mc.out, one
// "index:cheapest:matches:second_cheapest" entry per item. matches -1 = the page did
// not load (unknown, not "no competitors"): re-run just those, each item
// with the export's index as a 6th element.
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
      // Results render a while after load: poll up to 8s (a fixed 1.5s
      // wait missed 18 of 47 pages on 2026-12-18).
      frame.onload = async () => {
        for (let waited = 0; waited <= 8000; waited += 500) {
          await sleep(500);
          try {
            const doc = frame.contentDocument;
            const cards = [...doc.querySelectorAll('.poly-card')];
            const empty = /no hay publicaciones que coincidan/i.test(doc.body.innerText);
            if (!cards.length && !empty) continue;
            return finish(
              cards.map((c) => ({
                title: (c.querySelector('.poly-component__title') || c).innerText.split('\n')[0],
                link: compact((c.querySelector('a') || { href: '' }).href),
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
            return finish(null);
          }
        }
        finish(null);
      };
      document.body.appendChild(frame);
    });

  // A few searches at a time: one by one took ~17s each (2026-12-18).
  const WORKERS = 3;
  let next = 0;
  const check = async (i) => {
    // A 6th element keeps the export's index when re-checking a subset.
    const [query, key, minPrice, ourName, ownIds = '', index = i] = items[i];
    const own = ownIds.split(' ').filter(Boolean).map(compact);
    let cards = await load(query);
    if (cards === null) {
      await sleep(4000);
      cards = await load(query);
    }
    if (cards === null) {
      window.__mc.out.push(`${index}:0:-1`);
    } else {
      const ours = plain(ourName || '');
      const same = cards.filter((c) => {
        const bad = (plain(c.title).match(ACCESSORY) || [])[0];
        return (
          c.price >= minPrice &&
          compact(c.title).includes(key) &&
          !NOT_COMPARABLE.test(c.text) &&
          !own.some((id) => c.link.includes(id)) &&
          !(bad && !ours.includes(bad))
        );
      });
      const prices = same.map((c) => c.price).sort((a, b) => a - b);
      const cheapest = prices[0] || 0;
      window.__mc.out.push(`${index}:${cheapest}:${same.length}:${prices[1] || 0}`);
      const best = same.find((c) => c.price === cheapest);
      window.__mc.rows.push([index, cheapest, best ? best.title.slice(0, 60) : '']);
    }
    window.__mc.done += 1;
  };
  const worker = async () => {
    while (next < items.length) {
      await check(next++);
      await sleep(800);
    }
  };
  await Promise.all(Array.from({ length: WORKERS }, worker));
})(ITEMS);
