// live-overlay-v1.js
// Adds Yahoo's live price stream ON TOP of your existing data.js snapshot.
//
// The idea: data.js (refreshed every ~30 min by fetch_yf_v4.py) stays the base layer and is
// never touched. This file only *overlays* fresher prices when the live stream works.
// If Yahoo shuts the stream down, blocks it, or you switch it off, ticks simply stop
// and the page keeps showing the data.js numbers exactly as it does today.
//
// Kill switches (any one of them turns live mode off):
//   1. Set ENABLE_LIVE = false below
//   2. Add ?live=off to the page address
//   3. startLiveOverlay({ enabled: false })

import { YahooDirectStream } from './yahoo-direct.js';

const ENABLE_LIVE = true;       // master switch
const MAX_FAILED_CONNECTS = 4;  // after this many failed reconnects in a row, give up and stay on data.js
const FLUSH_MS = 1000;          // apply at most one batch of updates per second (keeps the page smooth)

/**
 * @param {object}   opts
 * @param {string[]} opts.symbols   Yahoo-style symbols, e.g. ['AAPL', '^GSPC', 'BTC-USD']
 * @param {(ticks: Map<string, {s,p,t,cp,v}>) => void} opts.onTicks
 *        Called about once a second with the LATEST tick per symbol that changed.
 *        s = symbol, p = price, cp = % change vs previous close, t = timestamp
 * @param {(status: 'live'|'waiting'|'fallback'|'off') => void} [opts.onStatus]
 *        'off'      live mode disabled, page uses data.js only
 *        'waiting'  connecting, or connected but no ticks yet (normal when markets are closed)
 *        'live'     ticks are arriving
 *        'fallback' stream failed repeatedly, page uses data.js only
 * @returns {{ setSymbols(list: string[]): void, stop(): void }}
 */
export function startLiveOverlay({ symbols, onTicks, onStatus = () => {}, enabled = true }) {
  const urlOff = new URLSearchParams(location.search).get('live') === 'off';
  if (!ENABLE_LIVE || !enabled || urlOff) {
    onStatus('off');
    return { setSymbols() {}, stop() {} };
  }

  let pending = new Map();
  let status = 'waiting';
  const setStatus = (s) => { if (s !== status) { status = s; onStatus(s); } };

  let stream;
  try {
    stream = new YahooDirectStream((tick) => {
      pending.set(tick.s, tick);
      setStatus('live');
    });
  } catch {
    onStatus('fallback');
    return { setSymbols() {}, stop() {} };
  }

  const flushTimer = setInterval(() => {
    if (!pending.size) return;
    const batch = pending;
    pending = new Map();
    console.log('ES', batch.get('ES=F'), 'AAPL', batch.get('AAPL'));
    try { onTicks(batch); } catch (e) { console.warn('live overlay: onTicks failed', e); }
  }, FLUSH_MS);

  // yahoo-direct.js counts consecutive failed reconnects in `retry` (reset to 0 on a good connect).
  const watchdog = setInterval(() => {
    if (stream.retry >= MAX_FAILED_CONNECTS) {
      console.warn('live overlay: Yahoo stream unavailable, staying on data.js snapshot');
      stop();
      onStatus('fallback');
    }
  }, 5000);

  function stop() {
    clearInterval(flushTimer);
    clearInterval(watchdog);
    stream.setSymbols([]); // closes the socket
    pending.clear();
  }

  onStatus('waiting');
  stream.setSymbols(symbols);

  return { setSymbols: (list) => stream.setSymbols(list), stop };
}
