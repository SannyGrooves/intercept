/* Antenna autoscan panel, shared by every page (opened from the top bar). */
(function () {
    'use strict';

    // tool -> the input that takes a frequency in MHz
    const INPUTS = {
        pager: 'frequency', sensor: 'sensorFrequency', rtlamr: 'rtlamrFrequency', morse: 'morseFrequency',
        ook: 'ookFrequency', meteor: 'meteorFrequency', sstv: 'sstvFrequency',
        sstv_general: 'sstvGeneralFrequency', aprs: 'aprsStripCustomFreq',
    };
    let panel, timer, bands = [], shown = '';

    const $ = (sel) => panel.querySelector(sel);
    const el = (tag, text, cls) => {
        const node = document.createElement(tag);
        if (text !== undefined) node.textContent = text;
        if (cls) node.className = cls;
        return node;
    };

    function currentTool() {
        const path = location.pathname.split('/').filter(Boolean)[0];
        if (path === 'adsb' || path === 'ais' || path === 'aprs' || path === 'satellite') return path;
        return document.body.getAttribute('data-mode') || 'pager';
    }

    async function api(url, method = 'GET', body) {
        const response = await fetch(url, {
            method,
            headers: body ? { 'Content-Type': 'application/json' } : undefined,
            body: body ? JSON.stringify(body) : undefined,
        });
        const data = await response.json().catch(() => ({}));
        if (!response.ok) throw new Error(data.message || `Request failed (${response.status})`);
        return data;
    }

    function build() {
        panel = el('aside', undefined, 'autoscan-panel');
        panel.setAttribute('aria-label', 'Antenna scanner');
        panel.innerHTML = `
            <header><strong>Antenna scanner</strong><button type="button" data-act="close" aria-label="Close">×</button></header>
            <label>Bands to scan<select data-f="bands" multiple size="6"></select></label>
            <div class="autoscan-row">
                <label>Dongle<input data-f="device" type="number" min="0" value="0"></label>
                <label>Gain (0 = auto)<input data-f="gain" type="number" min="0" max="50" value="40"></label>
                <label>PPM<input data-f="ppm" type="number" value="0"></label>
                <label title="How far above the noise a signal must be">Threshold dB<input data-f="threshold" type="number" min="3" max="40" value="10"></label>
            </div>
            <div class="autoscan-row">
                <button type="button" data-act="toggle">Start scan</button>
                <button type="button" data-act="clear">Clear results</button>
            </div>
            <p data-f="status" role="status"></p>
            <div class="autoscan-results"><table><thead><tr><th>MHz</th><th>SNR</th><th>Width</th><th>Seen</th><th></th></tr></thead><tbody></tbody></table></div>`;
        document.body.appendChild(panel);
        panel.addEventListener('click', onClick);
    }

    async function loadBands() {
        if (!bands.length) bands = (await api('/autoscan/bands')).bands;
        const tool = currentTool();
        const list = $('[data-f="bands"]');
        list.replaceChildren(...bands.map((b) => {
            const option = el('option', `${b.name}  ${b.start}–${b.end}`);
            option.value = b.id;
            option.selected = b.modes.includes(tool);
            return option;
        }));
        if (!list.selectedOptions.length) list.options[0].selected = true;
    }

    function use(freq, button) {
        const tool = currentTool();
        const mhz = freq.toFixed(4);
        const input = document.getElementById(INPUTS[tool]);
        if (tool === 'waterfall' && window.Waterfall) {
            window.Waterfall.quickTune(freq);
        } else if (input) {
            input.value = mhz;
            input.dispatchEvent(new Event('input', { bubbles: true }));
            input.dispatchEvent(new Event('change', { bubbles: true }));
        } else {
            navigator.clipboard?.writeText(mhz);
            button.textContent = 'Copied';
            return;
        }
        button.textContent = 'Set';
    }

    async function onClick(event) {
        const button = event.target.closest('button');
        if (!button) return;
        try {
            if (button.dataset.act === 'close') return close();
            if (button.dataset.freq) return use(Number(button.dataset.freq), button);
            if (button.dataset.act === 'clear') {
                await api('/autoscan/signals', 'DELETE');
            } else if (button.textContent === 'Stop scan') {
                await api('/autoscan/stop', 'POST');
            } else {
                await api('/autoscan/start', 'POST', {
                    bands: [...$('[data-f="bands"]').selectedOptions].map((o) => o.value),
                    device: $('[data-f="device"]').value,
                    gain: $('[data-f="gain"]').value,
                    ppm: $('[data-f="ppm"]').value,
                    threshold: $('[data-f="threshold"]').value,
                });
            }
            await refresh();
        } catch (error) {
            $('[data-f="status"]').textContent = error.message;
        }
    }

    async function refresh() {
        const data = await api('/autoscan/status');
        $('[data-act="toggle"]').textContent = data.running ? 'Stop scan' : 'Start scan';
        const count = `${data.signals.length} signals saved`;
        let status = data.running ? `Scanning ${data.band} · round ${data.rounds + 1} · ${data.new} new · ${count}` : count;
        if (data.error) status = `${data.error} · ${count}`;
        $('[data-f="status"]').textContent = status;
        const key = JSON.stringify(data.signals.map((s) => [s.freq_mhz, s.seen]));
        if (key === shown) return;
        shown = key;
        $('tbody').replaceChildren(...data.signals.map((s) => {
            const row = el('tr');
            row.append(el('td', s.freq_mhz.toFixed(4)), el('td', `${s.snr_db} dB`), el('td', `${s.width_khz} kHz`), el('td', `${s.seen}×`));
            const button = el('button', 'Use');
            button.type = 'button';
            button.dataset.freq = s.freq_mhz;
            const cell = el('td');
            cell.append(button);
            row.append(cell);
            return row;
        }));
    }

    function close() {
        clearInterval(timer);
        panel.classList.remove('open');
    }

    window.toggleAutoscan = async function () {
        if (!panel) build();
        if (panel.classList.contains('open')) return close();
        panel.classList.add('open');
        shown = '\0';
        try {
            await loadBands();
            await refresh();
        } catch (error) {
            $('[data-f="status"]').textContent = error.message;
        }
        clearInterval(timer);
        // the scan carries on when the panel is closed; this only follows it
        timer = setInterval(() => refresh().catch(() => {}), 2000);
    };
})();
