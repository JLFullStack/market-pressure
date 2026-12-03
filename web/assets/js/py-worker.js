// Web Worker da versão publicada (Cloudflare): roda o pacote Python marketpressure no Pyodide
// e responde os pedidos /api/* da página (core.js) com as mesmas rotas do server.py local
// (marketpressure/browser.py). Nenhum cálculo aqui: este arquivo só carrega o Python, repassa
// pedidos e respostas e busca em paralelo os históricos da varredura do screener.
//
// Mensagens: página → {id, method, path, body (texto JSON | null)}; Worker → {id, status, data}.
// Worker do tipo módulo (core.js: {type: 'module'}): o Pyodide não roda em Worker clássico.

// Pyodide servido pelo próprio site (copiado do pacote npm pelo build, em dist/pyodide/).
import { loadPyodide } from "../../pyodide/pyodide.mjs";

const PYODIDE_URL = new URL("../../pyodide/", import.meta.url).href;
const PY_BASE = new URL("../../py/", import.meta.url);
const SCAN_BATCH = 8; // históricos buscados ao mesmo tempo (como o batchSize do servidor)

const ready = (async () => {
    const pyodide = await loadPyodide({ indexURL: PYODIDE_URL });
    const manifest = await (await fetch(new URL("manifest.json", PY_BASE), { cache: "no-store" })).json();
    const dir = "/home/pyodide/marketpressure";
    // Todos os módulos num só arquivo (scripts/build.mjs), em cache pela versão.
    const response = await fetch(new URL(`bundle.json?v=${manifest.version}`, PY_BASE));
    if (!response.ok) throw new Error(`não foi possível carregar o código Python (HTTP ${response.status})`);
    const bundle = await response.json();
    for (const [file, text] of Object.entries(bundle)) {
        // Subpacotes (comum/, carteira/...): a pasta do arquivo antes dele.
        pyodide.FS.mkdirTree(`${dir}/${file}`.slice(0, `${dir}/${file}`.lastIndexOf("/")));
        pyodide.FS.writeFile(`${dir}/${file}`, text);
    }
    pyodide.runPython("import sys; sys.path.insert(0, '/home/pyodide')");
    const browser = pyodide.pyimport("marketpressure.browser");
    // Perfil da sessão, só para não pedir o que o Worker recusaria (worker/index.js decide).
    const me = await fetch("/auth/me", { cache: "no-store" }).then(r => (r.ok ? r.json() : null)).catch(() => null);
    browser.set_role(!!me?.admin);
    return browser;
})();

let scanning = false;

self.onmessage = async (event) => {
    const { id, method, path, body } = event.data;
    let browser;
    try {
        browser = await ready;
    } catch (err) {
        self.postMessage({ id, status: 500, data: { message: `falha ao carregar o Python no navegador: ${err.message}` } });
        return;
    }
    try {
        const out = JSON.parse(browser.handle(method, path, body));
        self.postMessage({ id, status: out.status, data: out.body });
    } catch (err) {
        self.postMessage({ id, status: 500, data: { message: `erro interno: ${err.message}` } });
    }
    if (!scanning && browser.take_scan_request()) runScan(browser);
};

// Varredura do screener em etapas (ver browser.py): busca SCAN_BATCH históricos em paralelo,
// entrega ao Python e analisa; entre um lote e outro o Worker responde o progresso à página.
async function runScan(browser) {
    scanning = true;
    try {
        const total = JSON.parse(browser.scan_begin());
        if (total === null) return;
        for (let start = 0; start < total; start += SCAN_BATCH) {
            // URL de cada ação do lote (só o trecho que falta no histórico salvo; null = em cache).
            const urls = JSON.parse(browser.scan_prepare(start, Math.min(start + SCAN_BATCH, total)));
            const responses = await Promise.all(urls.map(url => url && fetchSource(url)));
            urls.forEach((url, k) => {
                if (url) browser.prime(url, responses[k].status, responses[k].text);
                browser.scan_step(start + k);
            });
        }
        browser.scan_end();
    } catch (err) {
        console.error("varredura interrompida", err);
        browser.scan_end();
    } finally {
        scanning = false;
    }
}

async function fetchSource(url) {
    try {
        const response = await fetch(browserProxy(url));
        return { status: response.status, text: await response.text() };
    } catch (err) {
        return { status: 0, text: err.message };
    }
}

const browserProxy = (url) => `/proxy?url=${encodeURIComponent(url)}`;
