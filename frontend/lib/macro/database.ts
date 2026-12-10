import "server-only";

import { Pool } from "pg";

let pool: Pool | undefined;

export function macroDatabase(): Pool {
  if (pool) return pool;
  const connectionString = process.env.CMR_MACRO_READ_DATABASE_URL?.trim();
  if (!connectionString) throw new Error("Macro database is not configured");
  const url = new URL(connectionString);
  const loopback = ["localhost", "127.0.0.1", "[::1]"].includes(url.hostname);
  if (!["postgresql:", "postgres:"].includes(url.protocol) ||
      (!loopback && url.searchParams.get("sslmode") !== "verify-full")) {
    throw new Error("Invalid macro database configuration");
  }
  pool = new Pool({ connectionString, max: 3, connectionTimeoutMillis: 4_000, query_timeout: 7_000 });
  pool.on("error", () => console.error("Macro database idle connection failed"));
  return pool;
}
