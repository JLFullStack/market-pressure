// Monta dist/ para o Cloudflare (npm run build; o wrangler deploy roda antes de publicar):
// as páginas de web/ (index.html = Screener), o pacote marketpressure/, que o navegador
// executa no Pyodide (todos os .py num só arquivo, py/bundle.json, para carregar com um pedido
// só; py/manifest.json diz a versão), e o próprio
// Pyodide (pyodide/, do pacote npm), servido pelo mesmo domínio: sem depender de CDN, que
// redes corporativas e bloqueadores costumam barrar.
import { createHash } from "node:crypto";
import { cpSync, mkdirSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";

const root = join(dirname(fileURLToPath(import.meta.url)), "..");
const dist = join(root, "dist");
// Só o servidor HTTP local e a atualização diária ficam de fora (no navegador as rotas vêm de
// browser.py). Caminhos relativos ao pacote, com "/" (subpacotes: comum/, screener/, carteira/...).
const SKIP = new Set(["__main__.py", "server.py", "update.py"]);

// Esvazia dist/ sem apagar a pasta (no Windows o wrangler dev a mantém aberta).
mkdirSync(dist, { recursive: true });
for (const entry of readdirSync(dist)) rmSync(join(dist, entry), { recursive: true, force: true });
cpSync(join(root, "web"), dist, { recursive: true });
cpSync(join(dist, "analise_quantitativa_b3.html"), join(dist, "index.html"));

mkdirSync(join(dist, "py"), { recursive: true });
const hash = createHash("sha256");
const files = readdirSync(join(root, "marketpressure"), { recursive: true })
    .map(f => f.replaceAll("\\", "/"))
    .filter(f => f.endsWith(".py") && !f.includes("__pycache__") && !SKIP.has(f))
    .sort();
const bundle = {};
for (const file of files) {
    const text = readFileSync(join(root, "marketpressure", file), "utf8");
    hash.update(file).update(text);
    bundle[file] = text;
}
writeFileSync(join(dist, "py", "bundle.json"), JSON.stringify(bundle));
const PYODIDE_FILES = ["pyodide.mjs", "pyodide.asm.mjs", "pyodide.asm.wasm", "python_stdlib.zip", "pyodide-lock.json"];
mkdirSync(join(dist, "pyodide"));
for (const file of PYODIDE_FILES) cpSync(join(root, "node_modules", "pyodide", file), join(dist, "pyodide", file));

// version entra na URL do bundle: um deploy novo não reaproveita o cache antigo.
writeFileSync(join(dist, "py", "manifest.json"), JSON.stringify({ version: hash.digest("hex").slice(0, 12), files }));
console.log(`dist/ pronto: páginas de web/ e ${files.length} módulos Python`);
