// Tabelas do D1 da versão publicada, usadas pelo Worker (index.js, auth.js) e pelo script que
// cria usuários (scripts/create-user.mjs). Criadas no primeiro uso, sem migrações.
//
//   mp_tables / mp_backup  tabelas de marketpressure/comum/database.py, uma linha por tabela (texto JSON)
//   mp_users               contas (só o administrador cria; não há cadastro pela tela de login)
//   mp_sessions            sessões abertas (id = SHA-256 do token do cookie, nunca o token)
//   mp_login_attempts      falhas de login recentes por CPF/e-mail e por IP (bloqueio temporário)

export const SCHEMA = [
    "CREATE TABLE IF NOT EXISTS mp_tables (name TEXT PRIMARY KEY, rows TEXT NOT NULL, updated_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS mp_backup (name TEXT PRIMARY KEY, rows TEXT NOT NULL, updated_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS mp_users (id TEXT PRIMARY KEY, name TEXT NOT NULL, cpf TEXT NOT NULL UNIQUE, email TEXT NOT NULL UNIQUE, password_hash TEXT NOT NULL, admin INTEGER NOT NULL DEFAULT 0, created_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS mp_sessions (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, expires_at INTEGER NOT NULL)",
    "CREATE TABLE IF NOT EXISTS mp_login_attempts (key TEXT PRIMARY KEY, failures INTEGER NOT NULL, first_at INTEGER NOT NULL)",
];

// Tabelas do screener, comuns a todos os usuários, e os históricos salvos de cada ativo
// (history_{mercado}_{ticker}, ver marketpressure/comum/market_data.py), também comuns. As demais
// (carteiras) são de cada usuário e ficam em mp_tables com o nome "{id do usuário}/{tabela}";
// o Python não sabe disso. Todos os usuários leem as comuns; só o administrador e a atualização
// diária gravam nelas (index.js), porque um valor errado ali apareceria para todo mundo.
// ranking_alerts: o último aviso do ranking pelo Telegram (marketpressure/screener/ranking_alert.py).
// scan_ready, live_quotes e proventos_universe: o que a atualização automática deixa pronto para
// o site abrir rápido (ranking pronto, candle do dia e proventos da B3 do universo).
export const SHARED_TABLES = new Set(["universe", "scan", "scan_failures", "scan_analyses", "crossing_log", "cdi",
    "ranking_alerts", "scan_ready", "live_quotes", "proventos_universe"]);
export const SHARED_PREFIX = "history_";
export const isShared = (name) => SHARED_TABLES.has(name) || name.startsWith(SHARED_PREFIX);
