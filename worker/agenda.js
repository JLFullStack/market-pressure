// Disparo da atualização diária (marketpressure/update.py) pelo Cron Trigger do Worker.
//
// O agendamento do GitHub Actions (schedule) atrasa horas e descarta a maior parte das execuções
// (nov/2026: 1 a 3 por dia útil, das ~18 esperadas). O Cloudflare dispara no horário, então o
// Worker pede ao GitHub que rode o workflow (workflow_dispatch) nos mesmos horários; o schedule do
// workflow fica de reserva e se cala quando um disparo daqui chegou há pouco.
//
// Horários em wrangler.jsonc (triggers.crons, em UTC; dia da semana por nome, porque no Cloudflare
// 1 = domingo). Segredo GITHUB_DISPATCH_TOKEN: token fine-grained só deste repositório, com
// Actions: Read and write. Variável GITHUB_REPO = "dono/repositório".

export const WORKFLOW = "atualizacao-diaria.yml";
export const BRANCH = "main";

export async function dispatchUpdate(env, cron = "") {
    if (!env.GITHUB_DISPATCH_TOKEN || !env.GITHUB_REPO) {
        console.warn("atualização diária não disparada: falta GITHUB_DISPATCH_TOKEN ou GITHUB_REPO");
        return false;
    }
    const url = `https://api.github.com/repos/${env.GITHUB_REPO}/actions/workflows/${WORKFLOW}/dispatches`;
    const response = await fetch(url, {
        method: "POST",
        headers: {
            "Authorization": `Bearer ${env.GITHUB_DISPATCH_TOKEN}`,
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "market-pressure-worker",
            "Content-Type": "application/json",
        },
        body: JSON.stringify({ ref: BRANCH }),
    });
    if (response.status !== 204) {
        // O token nunca entra no log; só o status e a resposta do GitHub.
        console.error(`atualização diária não disparada (${cron}): GitHub respondeu ${response.status}`,
            (await response.text()).slice(0, 300));
        return false;
    }
    console.log(`atualização diária disparada (${cron})`);
    return true;
}
