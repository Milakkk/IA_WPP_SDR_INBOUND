const fs = require('fs');
const path = require('path');

const CONFIG_PATH = path.join(__dirname, 'routing.config.json');
let config = { defaultSeller: null, rules: [] };
try {
  const raw = fs.readFileSync(CONFIG_PATH, 'utf-8');
  config = JSON.parse(raw);
} catch (_) {}

function normalize(str) {
  return String(str || '').trim().toLowerCase();
}

function resolveSeller({ sector, ddd, state }) {
  const nSector = normalize(sector);
  const nDDD = String(ddd || '').trim();
  const nState = normalize(state);
  for (const rule of config.rules || []) {
    const sectors = (rule.sectors || []).map(normalize);
    const ddds = (rule.ddds || []).map((d) => String(d).trim());
    const states = (rule.states || []).map(normalize);
    const sectorMatch = !sectors.length || sectors.includes(nSector);
    const dddMatch = !ddds.length || ddds.includes(nDDD);
    const stateMatch = !states.length || states.includes(nState);
    if (sectorMatch && (dddMatch || stateMatch)) {
      return rule.seller;
    }
  }
  return config.defaultSeller || null;
}

function getSellerById(id) {
  const nId = normalize(id);
  for (const rule of config.rules || []) {
    if (normalize(rule?.seller?.id) === nId) return rule.seller;
  }
  if (normalize(config.defaultSeller?.id) === nId) return config.defaultSeller;
  return null;
}

module.exports = { resolveSeller, getSellerById };