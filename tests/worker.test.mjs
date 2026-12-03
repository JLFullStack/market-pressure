// Permissões do Worker da versão publicada: quem pode o quê, pelas rotas reais de worker/index.js e
// worker/auth.js, com um D1 em memória (node:sqlite) e sem rede. Rodar: npm run test:worker
import assert from "node:assert/strict";
import { before, beforeEach, test } from "node:test";
import { DatabaseSync } from "node:sqlite";
import worker from "../worker/index.js";
import { hashPassword } from "../worker/auth.js";
import { TEST_TEXT } from "../worker/notify.js";

// O Node não tem este método do Cloudflare (usado no token de serviço).
crypto.subtle.timingSafeEqual = (a, b) => Buffer.from(a).equals(Buffer.from(b));

const ORIGIN = "https://site.test";
const PASSWORD = "senha-de-teste-1";
const SERVICE_TOKEN = "token-de-servico";

// D1 mínimo sobre SQLite: prepare/bind/first/all/run e batch em transação.
function fakeD1() {
    const sqlite = new DatabaseSync(":memory:");
    const statement = (sql, params = []) => ({
        bind: (...values) => statement(sql, values),
        first: async () => sqlite.prepare(sql).get(...params) ?? null,
        all: async () => ({ results: sqlite.prepare(sql).all(...params) }),
        run: async () => sqlite.prepare(sql).run(...params),
        exec: () => sqlite.prepare(sql).run(...params),
    });
    return {
        sqlite,
        prepare: (sql) => statement(sql),
        batch: async (list) => {
            sqlite.exec("BEGIN");
            try {
                for (const s of list) s.exec();
                sqlite.exec("COMMIT");
            } catch (err) {
                sqlite.exec("ROLLBACK");
                throw err;
            }
            return [];
        },
    };
}

const db = fakeD1();
const env = {
    DB: db, SERVICE_TOKEN, BRAPI_TOKEN: "segredo-brapi", TELEGRAM_BOT_TOKEN: "segredo-bot",
    ASSETS: { fetch: async () => new Response("arquivo", { status: 200 }) },
};
const upstream = [];  // pedidos que saíram para as fontes externas

globalThis.fetch = async (target, init = {}) => {
    upstream.push({ url: String(target), method: init.method || "GET", body: init.body });
    if (String(target).endsWith("/getMe")) return Response.json({ ok: true, result: { username: "MPBot" } });
    if (String(target).endsWith("/sendMessage") && JSON.parse(init.body).chat_id === "99999") {
        return Response.json({ ok: false, description: "Bad Request: chat not found" }, { status: 400 });
    }
    if (String(target).startsWith("https://fc.yahoo.com")) return new Response("", { headers: { "Set-Cookie": "A=1; Path=/" } });
    if (String(target).includes("getcrumb")) return new Response("miolo");
    return new Response('{"ok":true}', { headers: { "Content-Type": "application/json" } });
};

async function call(method, path, { cookie, bearer, body, origin, accept } = {}) {
    const headers = {};
    if (cookie) headers.Cookie = cookie;
    if (bearer) headers.Authorization = `Bearer ${bearer}`;
    if (origin) headers.Origin = origin;
    if (accept) headers.Accept = accept;
    if (body !== undefined) headers["Content-Type"] = "application/json";
    return worker.fetch(new Request(ORIGIN + path, { method, headers, body: body === undefined ? undefined : JSON.stringify(body) }), env);
}

const put = (who, tables) => call("PUT", "/db", { ...who, body: { backup: false, tables } });
const stored = (name) => db.sqlite.prepare("SELECT rows FROM mp_tables WHERE name = ?").get(name)?.rows;
const proxyPath = (url) => `/proxy?url=${encodeURIComponent(url)}`;
const BRAPI = "https://brapi.dev/api/quote/list?limit=1";
const YAHOO_LIST = "https://query1.finance.yahoo.com/v1/finance/screener";
const YAHOO_CHART = "https://query1.finance.yahoo.com/v8/finance/chart/PETR4.SA?range=5d";

const ids = {};
const admin = {};
const alice = {};
const bob = {};

async function addUser(key, email, cpf, isAdmin) {
    ids[key] = crypto.randomUUID();
    db.sqlite.prepare("INSERT INTO mp_users (id, name, cpf, email, password_hash, admin, created_at) VALUES (?, ?, ?, ?, ?, ?, 0)")
        .run(ids[key], key, cpf, email, await hashPassword(PASSWORD), isAdmin ? 1 : 0);
    const response = await call("POST", "/auth/login", { body: { login: email, password: PASSWORD } });
    assert.equal(response.status, 200);
    return { cookie: response.headers.get("Set-Cookie").split(";")[0] };
}

before(async () => {
    await call("GET", "/login");   // cria as tabelas (ensureSchema)
    Object.assign(admin, await addUser("admin", "admin@teste.com", "11144477735", true));
    Object.assign(alice, await addUser("alice", "alice@teste.com", "52998224725", false));
    Object.assign(bob, await addUser("bob", "bob@teste.com", "39053344705", false));
});

beforeEach(() => { upstream.length = 0; });

// ---------------------------------------------------------------- Sem login

test("sem login nada é servido, além da tela de login", async () => {
    for (const path of ["/db?names=scan", proxyPath(YAHOO_CHART), "/py/manifest.json", "/pyodide/pyodide.mjs", "/assets/js/screener.js", "/auth/users", "/auth/me"]) {
        assert.equal((await call("GET", path)).status, 401, path);
    }
    assert.equal((await put({}, { scan: "[]" })).status, 401);
    const page = await call("GET", "/carteira", { accept: "text/html" });
    assert.equal(page.status, 302);
    assert.match(page.headers.get("Location"), /\/login\?next=/);
    assert.equal((await call("GET", "/login")).status, 200);
});

test("cookie inventado não abre sessão", async () => {
    assert.equal((await call("GET", "/auth/me", { cookie: "mp_session=inventado" })).status, 401);
});

test("outro site não envia pedidos em nome de quem está logado", async () => {
    const response = await call("PUT", "/db", { ...admin, origin: "https://ruim.test", body: { tables: { scan: "[]" } } });
    assert.equal(response.status, 403);
});

// ---------------------------------------------------------------- Contas

test("usuário comum não gerencia contas", async () => {
    assert.equal((await call("GET", "/auth/users", alice)).status, 403);
    assert.equal((await call("POST", "/auth/users", { ...alice, body: { name: "X", cpf: "16899535009", email: "x@teste.com", password: PASSWORD } })).status, 403);
    assert.equal((await call("POST", "/auth/users/password", { ...alice, body: { id: ids.admin, password: "outra-senha-99" } })).status, 403);
    assert.equal((await call("DELETE", `/auth/users?id=${ids.bob}`, alice)).status, 403);
    assert.ok(db.sqlite.prepare("SELECT 1 FROM mp_users WHERE id = ?").get(ids.bob));
    assert.equal(db.sqlite.prepare("SELECT 1 FROM mp_users WHERE email = 'x@teste.com'").get(), undefined);
});

test("/auth/me informa o perfil de cada um", async () => {
    assert.equal((await (await call("GET", "/auth/me", admin)).json()).admin, true);
    assert.equal((await (await call("GET", "/auth/me", alice)).json()).admin, false);
});

test("administrador gerencia contas, e a conta criada nunca é administradora", async () => {
    const list = await (await call("GET", "/auth/users", admin)).json();
    assert.ok(list.users.some(u => u.id === ids.alice));
    assert.ok(list.users.every(u => !("password_hash" in u)));
    const body = { name: "Nova", cpf: "16899535009", email: "nova@teste.com", password: PASSWORD, admin: true };
    assert.equal((await call("POST", "/auth/users", { ...admin, body })).status, 200);
    const row = db.sqlite.prepare("SELECT id, admin FROM mp_users WHERE email = 'nova@teste.com'").get();
    assert.equal(row.admin, 0);
    assert.equal((await call("DELETE", `/auth/users?id=${row.id}`, admin)).status, 200);
});

test("a conta do administrador não pode ser excluída", async () => {
    assert.equal((await call("DELETE", `/auth/users?id=${ids.admin}`, admin)).status, 400);
    assert.ok(db.sqlite.prepare("SELECT 1 FROM mp_users WHERE id = ?").get(ids.admin));
});

test("excluir uma conta apaga só os dados dela", async () => {
    const carol = await addUser("carol", "carol@teste.com", "71428793860", false);
    await put(carol, { portfolios: '[{"id":"c"}]' });
    await put(bob, { portfolios: '[{"id":"b"}]' });
    assert.equal((await call("DELETE", `/auth/users?id=${ids.carol}`, admin)).status, 200);
    assert.equal(stored(`${ids.carol}/portfolios`), undefined);
    assert.equal(stored(`${ids.bob}/portfolios`), '[{"id":"b"}]');
    assert.equal((await call("GET", "/auth/me", carol)).status, 401);   // a sessão também acabou
});

// ---------------------------------------------------------------- Tabelas comuns

test("usuário comum lê as tabelas comuns, mas não grava", async () => {
    assert.equal((await put(admin, { scan: '[{"version":1}]' })).status, 200);
    const read = await call("GET", "/db?names=scan", alice);
    assert.deepEqual(await read.json(), { scan: [{ version: 1 }] });
    for (const name of ["scan", "scan_analyses", "scan_failures", "crossing_log", "ranking_alerts", "universe", "history_b3_petr4", "history_novo"]) {
        assert.equal((await put(alice, { [name]: "[]" })).status, 403, name);
    }
    assert.equal(stored("scan"), '[{"version":1}]');
    assert.equal(stored("history_novo"), undefined);
});

test("um pedido com tabela comum e própria não grava nenhuma", async () => {
    assert.equal((await put(alice, { portfolios: '[{"id":"misto"}]', universe: "[]" })).status, 403);
    assert.notEqual(stored(`${ids.alice}/portfolios`), '[{"id":"misto"}]');
});

test("administrador e token de serviço gravam as comuns", async () => {
    assert.equal((await put(admin, { history_b3_vale3: '[{"a":1}]' })).status, 200);
    assert.equal((await put({ bearer: SERVICE_TOKEN }, { universe: '[{"b":2}]' })).status, 200);
    assert.equal((await put({ bearer: SERVICE_TOKEN }, { ranking_alerts: '[{"kind":"acoes"}]' })).status, 200);
    assert.equal(stored("history_b3_vale3"), '[{"a":1}]');
    assert.equal(stored("universe"), '[{"b":2}]');
    assert.equal(stored("ranking_alerts"), '[{"kind":"acoes"}]');
});

// ---------------------------------------------------------------- Tabelas de cada usuário

test("cada usuário só vê as próprias tabelas, mesmo o administrador", async () => {
    await put(alice, { transactions: '[{"dono":"alice"}]' });
    await put(bob, { transactions: '[{"dono":"bob"}]' });
    const seen = async (who) => (await (await call("GET", "/db?names=transactions", who)).json()).transactions;
    assert.deepEqual(await seen(alice), [{ dono: "alice" }]);
    assert.deepEqual(await seen(bob), [{ dono: "bob" }]);
    assert.equal(await seen(admin), null);
});

test("nome de tabela não alcança a tabela de outro usuário nem as do sistema", async () => {
    for (const name of [`${ids.bob}/transactions`, "../transactions", "mp_users;--", "a,b/c"]) {
        const read = await call("GET", `/db?names=${encodeURIComponent(name)}`, alice);
        assert.equal(read.status, 400, name);
        assert.equal((await put(alice, { [name]: "[]" })).status, 400, name);
    }
    // "mp_users" é um nome válido, mas vira uma tabela da própria conta, não a do sistema.
    const read = await (await call("GET", "/db?names=mp_users", alice)).json();
    assert.equal(read.mp_users, null);
});

// ---------------------------------------------------------------- Token de serviço

test("o token de serviço não alcança dados de usuários nem contas", async () => {
    const service = { bearer: SERVICE_TOKEN };
    assert.equal((await put(service, { portfolios: "[]" })).status, 403);
    assert.equal((await call("GET", "/db?names=portfolios", service)).status, 403);
    assert.equal((await call("GET", "/auth/users", service)).status, 401);
    assert.equal((await call("GET", "/py/manifest.json", service)).status, 404);
    assert.equal((await call("GET", "/db?names=scan", { bearer: "token-errado" })).status, 401);
});

// ---------------------------------------------------------------- Fontes externas

test("usuário comum busca candles, mas não a lista de ativos nem a brapi", async () => {
    assert.equal((await call("GET", proxyPath(YAHOO_CHART), alice)).status, 200);
    assert.equal((await call("GET", proxyPath(BRAPI), alice)).status, 403);
    assert.equal((await call("POST", proxyPath(YAHOO_LIST), { ...alice, body: {} })).status, 403);
    assert.deepEqual(upstream.map(u => u.url), [YAHOO_CHART]);
});

test("administrador e token de serviço atualizam a lista; o token da brapi fica no servidor", async () => {
    for (const who of [admin, { bearer: SERVICE_TOKEN }]) {
        upstream.length = 0;
        const response = await call("GET", proxyPath(BRAPI), who);
        assert.equal(response.status, 200);
        assert.match(upstream[0].url, /token=segredo-brapi/);
        assert.doesNotMatch(await response.text(), /segredo-brapi/);
        assert.equal((await call("POST", proxyPath(YAHOO_LIST), { ...who, body: {} })).status, 200);
    }
});

test("o repasse não aceita outros sites, nem para o administrador", async () => {
    for (const url of ["https://exemplo.test/x", "http://query1.finance.yahoo.com/x", "nao-e-url"]) {
        assert.equal((await call("GET", proxyPath(url), admin)).status, 400, url);
    }
    assert.equal((await call("POST", proxyPath(YAHOO_CHART), { ...admin, body: {} })).status, 405);
    assert.equal(upstream.length, 0);
});

// ---------------------------------------------------------------- Telegram

const telegramSettings = (who, chatId, enabled = true) =>
    put(who, { settings_telegram: JSON.stringify([{ enabled, chat_id: chatId }]) });
const messages = () => upstream.filter(u => u.url.endsWith("/sendMessage")).map(u => JSON.parse(u.body));

test("o bot é informado sem o token", async () => {
    assert.equal((await call("GET", "/notify/info")).status, 401);
    const response = await call("GET", "/notify/info", alice);
    assert.deepEqual(await response.json(), { configured: true, bot: "MPBot" });
});

test("o teste vai para o chat salvo do próprio usuário, nunca para um chat do pedido", async () => {
    assert.equal((await call("POST", "/notify/test", { ...alice, body: {} })).status, 400);   // nada salvo
    await telegramSettings(alice, "1234567");
    const response = await call("POST", "/notify/test", { ...alice, body: { chat_id: "7654321" } });
    assert.equal(response.status, 200);
    assert.doesNotMatch(await response.text(), /segredo-bot/);
    assert.deepEqual(messages().map(m => [m.chat_id, m.text]), [["1234567", TEST_TEXT]]);
    assert.ok(upstream.every(u => !u.url.includes("api.telegram.org") || u.url.includes("botsegredo-bot/")));
});

test("o teste diz o motivo quando o Telegram recusa e tem limite por usuário", async () => {
    await telegramSettings(bob, "99999");
    const refused = await call("POST", "/notify/test", { ...bob, body: {} });
    assert.equal(refused.status, 502);
    assert.match((await refused.json()).description, /chat not found/);
    for (let i = 0; i < 4; i++) await call("POST", "/notify/test", { ...bob, body: {} });
    assert.equal((await call("POST", "/notify/test", { ...bob, body: {} })).status, 429);
    assert.equal(messages().length, 5);
});

test("só a atualização diária envia a todos, e só a quem ligou o aviso", async () => {
    await telegramSettings(alice, "1234567");
    await telegramSettings(bob, "99999");                 // o Telegram recusa este chat
    await telegramSettings(admin, "7777777", false);      // aviso desligado
    assert.equal((await call("POST", "/notify/send", { ...alice, body: { text: "oi" } })).status, 403);
    assert.equal((await call("POST", "/notify/test", { bearer: SERVICE_TOKEN, body: {} })).status, 403);
    assert.equal((await call("POST", "/notify/send", { bearer: SERVICE_TOKEN, body: { text: "" } })).status, 400);
    upstream.length = 0;
    const response = await call("POST", "/notify/send", { bearer: SERVICE_TOKEN, body: { text: "ranking" } });
    assert.deepEqual(await response.json(), { configured: true, recipients: 2, sent: 1, failed: 1 });
    assert.deepEqual(messages().map(m => [m.chat_id, m.text]).sort(), [["1234567", "ranking"], ["99999", "ranking"]]);
});

test("favoritos: a atualização lê só as listas de quem ligou o aviso e envia a um usuário por vez", async () => {
    const settings = (who, chatId, favorites) => put(who, { settings_telegram: JSON.stringify([{ enabled: false, favorites, chat_id: chatId }]) });
    await settings(alice, "1234567", true);
    await settings(bob, "2345678", false);              // aviso dos favoritos desligado
    await put(alice, { watchlist: JSON.stringify([{ ticker: "PETR4", market: "b3", added: "2026-11-27" }, { ticker: "x/y", market: "b3" }]),
                       portfolios: JSON.stringify([{ id: "c1", name: "Segredo" }]) });
    await put(bob, { watchlist: JSON.stringify([{ ticker: "VALE3", market: "b3" }]) });
    // Usuários não usam as rotas do serviço; o serviço não usa as dos usuários.
    for (const [method, path] of [["GET", "/notify/watchlists"], ["POST", "/notify/user"]]) {
        assert.equal((await call(method, path, { ...alice, ...(method === "POST" ? { body: {} } : {}) })).status, 403, path);
    }
    const response = await call("GET", "/notify/watchlists", { bearer: SERVICE_TOKEN });
    const data = await response.json();
    assert.deepEqual(data.users, [{ user: ids.alice, list: [{ ticker: "PETR4", market: "b3" }], state: [] }]);
    assert.ok(!JSON.stringify(data).includes("1234567"), "o número do chat não sai do Worker");
    assert.ok(!JSON.stringify(data).includes("Segredo"), "as carteiras não saem do Worker");
    // Envio a um usuário: só com o aviso ligado, e grava o que foi avisado na tabela dele.
    const state = [{ ticker: "PETR4", market: "b3", status: "comprar", ref_date: "2026-11-27" }, { ticker: "<x>", status: "y" }];
    assert.equal((await call("POST", "/notify/user", { bearer: SERVICE_TOKEN, body: { user: ids.bob, text: "oi" } })).status, 409);
    assert.equal((await call("POST", "/notify/user", { bearer: SERVICE_TOKEN, body: { user: "nao-existe", text: "oi" } })).status, 404);
    assert.equal((await call("POST", "/notify/user", { bearer: SERVICE_TOKEN, body: { user: `${ids.alice}/x`, text: "oi" } })).status, 400);
    upstream.length = 0;
    const sent = await call("POST", "/notify/user", { bearer: SERVICE_TOKEN, body: { user: ids.alice, text: "favoritos", state } });
    assert.equal(sent.status, 200);
    assert.deepEqual(messages().map(m => [m.chat_id, m.text]), [["1234567", "favoritos"]]);
    assert.deepEqual(JSON.parse(stored(`${ids.alice}/watchlist_alerts`)), [state[0]]);
    const again = await (await call("GET", "/notify/watchlists", { bearer: SERVICE_TOKEN })).json();
    assert.deepEqual(again.users[0].state, [state[0]]);
    // Dia sem novidade: só o estado, sem mensagem.
    upstream.length = 0;
    const quiet = [{ ...state[0], status: "perto", ref_date: "2026-11-28" }];
    assert.equal((await call("POST", "/notify/user", { bearer: SERVICE_TOKEN, body: { user: ids.alice, text: "", state: quiet } })).status, 200);
    assert.equal(messages().length, 0);
    assert.deepEqual(JSON.parse(stored(`${ids.alice}/watchlist_alerts`)), quiet);
    assert.equal((await call("POST", "/notify/user", { bearer: SERVICE_TOKEN, body: { user: ids.alice, text: "" } })).status, 400);
});

test("Cron Trigger: dispara o workflow da atualização diária no GitHub", async () => {
    const waits = [];
    const ctx = { waitUntil: (p) => waits.push(p) };
    const controller = { cron: "7,37 13-20 * * MON-FRI", scheduledTime: Date.now() };
    // Sem o token, nada sai.
    upstream.length = 0;
    await worker.scheduled(controller, env, ctx);
    await Promise.all(waits);
    assert.equal(upstream.length, 0);
    // Com o token: um POST de workflow_dispatch na branch main, com o token só no cabeçalho.
    const withToken = { ...env, GITHUB_DISPATCH_TOKEN: "segredo-github", GITHUB_REPO: "dono/repo" };
    const sent = [];
    const original = globalThis.fetch;
    globalThis.fetch = async (target, init = {}) => {
        sent.push({ url: String(target), init });
        return new Response(null, { status: 204 });
    };
    try {
        waits.length = 0;
        await worker.scheduled(controller, withToken, ctx);
        assert.equal(await waits[0], true);
        assert.equal(sent.length, 1);
        assert.equal(sent[0].url, "https://api.github.com/repos/dono/repo/actions/workflows/atualizacao-diaria.yml/dispatches");
        assert.equal(sent[0].init.method, "POST");
        assert.equal(sent[0].init.headers.Authorization, "Bearer segredo-github");
        assert.deepEqual(JSON.parse(sent[0].init.body), { ref: "main" });
        // Recusa do GitHub: não quebra o Worker, só registra.
        globalThis.fetch = async () => Response.json({ message: "Bad credentials" }, { status: 401 });
        waits.length = 0;
        await worker.scheduled(controller, withToken, ctx);
        assert.equal(await waits[0], false);
    } finally {
        globalThis.fetch = original;
    }
});

test("Cron Trigger: os horários do Worker são os do workflow", async () => {
    const { readFileSync } = await import("node:fs");
    const wrangler = readFileSync(new URL("../wrangler.jsonc", import.meta.url), "utf8");
    const workflow = readFileSync(new URL("../.github/workflows/atualizacao-diaria.yml", import.meta.url), "utf8");
    const days = { "MON-FRI": "1-5", "TUE-SAT": "2-6" };
    const worker = [...wrangler.matchAll(/^\s*"([0-9,\- *]+ (MON-FRI|TUE-SAT))"/gm)]
        .map(([, cron, d]) => cron.replace(d, days[d]));
    const github = [...workflow.matchAll(/- cron: "([^"]+)"/g)].map(m => m[1]);
    assert.ok(worker.length >= 3);
    assert.deepEqual(worker.sort(), github.sort());
});
