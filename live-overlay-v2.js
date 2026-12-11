// v2: identical to live-overlay-v1.js except it loads yahoo-direct-v2.js
import { YahooDirectStream } from './yahoo-direct-v2.js';
const ENABLE_LIVE = true;
const MAX_FAILED_CONNECTS = 4;
const FLUSH_MS = 1000;

export function startLiveOverlay({ symbols, onTicks, onStatus = () => {}, enabled = true }) {
  const urlOff = new URLSearchParams(location.search).get('live') === 'off';
  if (!ENABLE_LIVE || !enabled || urlOff) { onStatus('off'); return { setSymbols() {}, stop() {} }; }
  let pending = new Map();
  let status = 'waiting';
  const setStatus = (s) => { if (s !== status) { status = s; onStatus(s); } };
  let stream;
  try {
    stream = new YahooDirectStream((tick) => { pending.set(tick.s, tick); setStatus('live'); });
  } catch { onStatus('fallback'); return { setSymbols() {}, stop() {} }; }
  const flushTimer = setInterval(() => {
    if (!pending.size) return;
    const batch = pending; pending = new Map();
    try { onTicks(batch); } catch (e) { console.warn('live overlay: onTicks failed', e); }
  }, FLUSH_MS);
  const watchdog = setInterval(() => {
    if (stream.retry >= MAX_FAILED_CONNECTS) {
      console.warn('live overlay: Yahoo stream unavailable, staying on data.js snapshot');
      stop(); onStatus('fallback');
    }
  }, 5000);
  function stop() { clearInterval(flushTimer); clearInterval(watchdog); stream.setSymbols([]); pending.clear(); }
  onStatus('waiting');
  stream.setSymbols(symbols);
  return { setSymbols: (list) => stream.setSymbols(list), stop };
}
