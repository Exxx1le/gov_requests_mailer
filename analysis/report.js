'use strict';
const byId = id => document.getElementById(id);
const rows = [...document.querySelectorAll('article')];
const buttons = [...document.querySelectorAll('nav button')];
const controls = [...document.querySelectorAll('input, select')];
const normalize = text => text.toLowerCase().replace(/ё/g, 'е').replace(/№\s*/g, '').replace(/\s+/g, ' ').trim();
const texts = rows.map(row => normalize(row.textContent));
let group = rows[0]?.dataset.s === 'irrelevant' ? '' : (rows[0]?.dataset.s || '');

function draw() {
  const query = normalize(byId('q').value);
  const week = byId('week')?.value;
  const authority = byId('au').value;
  const topic = byId('topic').value;
  const why = byId('why').value;
  buttons.forEach(button => button.setAttribute('aria-pressed', String(button.dataset.v === group)));
  let count = 0;
  rows.forEach((row, index) => {
    const data = row.dataset;
    row.hidden = Boolean(
      (group && group !== data.s) || (week && week !== data.w) ||
      (authority && !data.a.split(' ').includes(authority)) ||
      (topic && !data.t.split(' ').includes(topic)) ||
      (why && why !== data.k) || !texts[index].includes(query)
    );
    if (!row.hidden) count++;
  });
  if (rows.length) {
    byId('count').textContent = count ? 'Показано ' + count + ' из ' + rows.length
      : 'Нет совпадений. Сбросьте фильтры или уточните запрос.';
  }
}
buttons.forEach(button => button.addEventListener('click', () => {
  group = button.dataset.v;
  byId('why').value = '';
  draw();
}));
controls.forEach(control => control.addEventListener('input', () => {
  if (control.id === 'why' && control.value) group = 'potentially_relevant';
  if (control.id === 'q' && control.value) {
    group = '';
    byId('why').value = '';
  }
  draw();
}));
byId('reset').addEventListener('click', () => {
  controls.forEach(control => { control.value = ''; });
  group = '';
  draw();
});
byId('filters').hidden = false;
draw();
