/**
 * duckdbService.ts — DuckDB WASM singleton with OPFS persistence + localStorage metadata.
 *
 * Responsibilities:
 *   1. Initialize DuckDB WASM once (lazy, on first call)
 *   2. Persist the database to OPFS so ALL tables survive page refresh
 *   3. Persist file metadata (name, type, schemas) to localStorage for UI restore
 *   4. Load CSV/JSON strings into DuckDB tables
 *   5. Execute arbitrary SQL and return JSON arrays
 *   6. Extract schema metadata (column names, types, row count, sample rows)
 *
 * Usage:
 *   import { initDuckDB, loadCSV, executeSQL, getSchema, clearData,
 *            getPersistedFileMeta, persistFileMeta, clearPersistedState,
 *            isDuckDBReady } from './duckdbService';
 */
import * as duckdb from '@duckdb/duckdb-wasm';

// ── Singleton state ────────────────────────────────────────────────────────
let db: duckdb.AsyncDuckDB | null = null;
let conn: duckdb.AsyncDuckDBConnection | null = null;
let initialized = false;
let initializing: Promise<void> | null = null;

const OPFS_DB_NAME = 'analytics_duckdb';
// Per-conversation file registries: analytics_files_<sessionId> (or _draft for
// uploads made before the first message creates a session).
const FILES_KEY_PREFIX = 'analytics_files_';
const DRAFT_SCOPE = 'draft';
// Legacy GLOBAL registry key from before files were conversation-scoped.
const LEGACY_FILE_META_KEY = 'analytics_file_meta';

// ── Public API ─────────────────────────────────────────────────────────────

/**
 * Initialize DuckDB WASM with OPFS persistence.
 * Safe to call multiple times — only runs once.
 * The database file is stored in OPFS so ALL tables survive page refreshes.
 */
export async function initDuckDB(): Promise<void> {
  if (initialized) return;
  if (initializing) return initializing;

  initializing = (async () => {
    try {
      // Locate the WASM bundles from node_modules (Vite serves them)
      const DUCKDB_BUNDLES = await duckdb.selectBundle({
        mvp: {
          mainModule: new URL('@duckdb/duckdb-wasm/dist/duckdb-mvp.wasm', import.meta.url).href,
          mainWorker: new URL('@duckdb/duckdb-wasm/dist/duckdb-browser-mvp.worker.js', import.meta.url).href,
        },
        eh: {
          mainModule: new URL('@duckdb/duckdb-wasm/dist/duckdb-eh.wasm', import.meta.url).href,
          mainWorker: new URL('@duckdb/duckdb-wasm/dist/duckdb-browser-eh.worker.js', import.meta.url).href,
        },
      });

      const logger = new duckdb.ConsoleLogger();
      const worker = new Worker(DUCKDB_BUNDLES.mainWorker!);
      db = new duckdb.AsyncDuckDB(logger, worker);
      await db.instantiate(DUCKDB_BUNDLES.mainModule);

      // ═══════════════════════════════════════════════════════════════
      // KEY FIX: Open an OPFS-persisted database so ALL tables survive
      // page refreshes. Previously we only used db.connect() which is
      // in-memory and was wiped on every page load.
      // ═══════════════════════════════════════════════════════════════
      try {
        await db.open({ path: OPFS_DB_NAME });
        console.log('[DuckDB] ✓ Opened persistent OPFS database:', OPFS_DB_NAME);
      } catch (openErr) {
        console.warn('[DuckDB] OPFS open failed, falling back to in-memory:', openErr);
      }

      conn = await db.connect();
      initialized = true;
      console.log('[DuckDB] ✓ Initialized successfully (OPFS persisted)');
    } catch (err) {
      console.error('[DuckDB] Initialization failed:', err);
      throw err;
    }
  })();

  return initializing;
}

/**
 * Per-file metadata persisted to localStorage.
 * Survives page refreshes so the UI can restore the file pills + schema info.
 */
export interface PersistedFileEntry {
  fileName: string;
  fileSize: number;
  fileType: 'sheet' | 'pdf' | 'image' | null;
  tableNames: string[];
  uploadedAt: string; // ISO timestamp
  context?: string; // per-file AI context (schema summary / extracted content)
}

/**
 * Build a collision-proof DuckDB table name from the source file + sheet name.
 * Worksheet names alone collide constantly ("Sheet1" is the Excel default), and
 * loadCSV() drops any existing table with the same name — so two files with a
 * "Sheet1" would silently replace each other's data. Namespacing by filename
 * means only re-uploading the SAME file replaces its tables (desired refresh).
 */
export function makeTableName(fileName: string, sheetName: string): string {
  const clean = (s: string) =>
    s.toLowerCase().replace(/[^a-z0-9]+/g, '_').replace(/^_+|_+$/g, '') || 't';
  const base = fileName.replace(/\.[^.]+$/, ''); // strip extension
  let name = `${clean(base)}__${clean(sheetName)}`;
  if (/^\d/.test(name)) name = 't_' + name;
  return name.slice(0, 63);
}

// ── Conversation-scoped file registries ────────────────────────────────────
// Files/tables are attached to the CONVERSATION they were uploaded in, not to
// the app globally. sessionId === null means the "draft" scope (a new chat
// that hasn't sent its first message yet — no session id exists).

function filesScopeKey(sessionId: string | null): string {
  return FILES_KEY_PREFIX + (sessionId ?? DRAFT_SCOPE);
}

/**
 * Get the file entries attached to one conversation (or the draft scope).
 */
export function getScopedFileEntries(sessionId: string | null): PersistedFileEntry[] {
  try {
    const raw = localStorage.getItem(filesScopeKey(sessionId));
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    return Array.isArray(parsed) ? (parsed as PersistedFileEntry[]) : [];
  } catch {
    return [];
  }
}

/**
 * Save the file entries for one conversation (or the draft scope).
 */
export function saveScopedFileEntries(sessionId: string | null, entries: PersistedFileEntry[]): void {
  try {
    const key = filesScopeKey(sessionId);
    if (entries.length > 0) {
      localStorage.setItem(key, JSON.stringify(entries));
    } else {
      localStorage.removeItem(key);
    }
  } catch (err) {
    console.warn('[DuckDB] Failed to persist scoped file entries:', err);
  }
}

/**
 * When a new conversation gets its session id (first response), move any files
 * uploaded before that point from the draft scope into the session's scope.
 */
export function migrateDraftFilesToSession(sessionId: string): void {
  const draft = getScopedFileEntries(null);
  if (draft.length === 0) return;
  const existing = getScopedFileEntries(sessionId);
  const names = new Set(draft.map((e) => e.fileName));
  saveScopedFileEntries(sessionId, [...existing.filter((e) => !names.has(e.fileName)), ...draft]);
  saveScopedFileEntries(null, []);
  console.log(`[DuckDB] Migrated ${draft.length} draft file(s) to session ${sessionId}`);
}

/**
 * True if any OTHER conversation's registry references this DuckDB table.
 * Tables are namespaced by filename, so the same file uploaded in two
 * conversations maps to the same table — dropping it for one conversation
 * must not break the other.
 */
export function isTableReferencedElsewhere(tableName: string, excludeSessionId: string | null): boolean {
  const excludeKey = filesScopeKey(excludeSessionId);
  try {
    for (let i = 0; i < localStorage.length; i++) {
      const key = localStorage.key(i);
      if (!key || !key.startsWith(FILES_KEY_PREFIX) || key === excludeKey) continue;
      const raw = localStorage.getItem(key);
      if (!raw) continue;
      try {
        const entries = JSON.parse(raw);
        if (
          Array.isArray(entries) &&
          entries.some((e: any) => Array.isArray(e?.tableNames) && e.tableNames.includes(tableName))
        ) {
          return true;
        }
      } catch { /* skip unparseable */ }
    }
  } catch { /* localStorage unavailable */ }
  return false;
}

/**
 * One-time cleanup of the pre-scoping GLOBAL registry key. Its tables remain
 * in OPFS and re-link when the same file is re-uploaded into a conversation.
 */
export function clearLegacyGlobalFileMeta(): void {
  try {
    localStorage.removeItem(LEGACY_FILE_META_KEY);
  } catch { /* ignore */ }
}

/**
 * Check if DuckDB is ready to accept queries.
 */
export function isDuckDBReady(): boolean {
  return initialized && conn !== null;
}

/**
 * Load a CSV string into DuckDB as the `user_data` table.
 * Drops any existing `user_data` table first.
 * Returns the schema of the newly created table.
 */
export async function loadCSV(csvString: string, tableName = 'user_data'): Promise<SchemaInfo> {
  if (!conn) throw new Error('DuckDB not initialized. Call initDuckDB() first.');

  // Drop existing table if any
  await conn.query(`DROP TABLE IF EXISTS "${tableName}"`);

  // Register the CSV as a virtual file, then create a table from it
  const fileName = `${tableName}.csv`;
  await db!.registerFileText(fileName, csvString);
  await conn.query(`
    CREATE TABLE "${tableName}" AS
    SELECT * FROM read_csv_auto('${fileName}', header=true, sample_size=-1)
  `);

  console.log(`[DuckDB] ✓ CSV loaded into "${tableName}" table`);

  // Extract and return schema
  return getSchema(tableName);
}

/**
 * Sanitize a value from DuckDB Arrow results.
 * Converts BigInt to Number (safe for values < 2^53) and handles other edge cases.
 */
function sanitizeValue(val: unknown): unknown {
  if (typeof val === 'bigint') return Number(val);
  if (val instanceof Date) return val.toISOString();
  if (val === null || val === undefined) return null;
  return val;
}

/**
 * Execute a SQL query and return the results as a JSON array.
 * Each row is a plain JS object with column names as keys.
 */
export async function executeSQL(sql: string): Promise<Record<string, unknown>[]> {
  if (!conn) throw new Error('DuckDB not initialized. Call initDuckDB() first.');

  try {
    const result = await conn.query(sql);

    // Convert Arrow table to plain JS objects
    const rows: Record<string, unknown>[] = [];
    const columns = result.schema.fields.map(f => f.name);

    for (let i = 0; i < result.numRows; i++) {
      const row: Record<string, unknown> = {};
      for (const col of columns) {
        const colData = result.getChild(col);
        if (colData) {
          row[col] = sanitizeValue(colData.get(i));
        }
      }
      rows.push(row);
    }

    return rows;
  } catch (err: any) {
    console.error('[DuckDB] SQL execution failed:', err.message);
    throw new Error(`SQL Error: ${err.message}`);
  }
}

/**
 * Schema metadata returned by getSchema().
 */
export interface SchemaColumn {
  name: string;
  type: string;
}

export interface SchemaInfo {
  columns: SchemaColumn[];
  rowCount: number;
  sampleRows: Record<string, unknown>[];
}

/**
 * Extract the schema of the `user_data` table.
 * Returns column names, types, row count, and the first 5 sample rows.
 */
export async function getSchema(tableName = 'user_data'): Promise<SchemaInfo> {
  if (!conn) throw new Error('DuckDB not initialized. Call initDuckDB() first.');

  // Get column info
  const colResult = await conn.query(`
    SELECT column_name, data_type 
    FROM information_schema.columns 
    WHERE table_name = '${tableName}'
    ORDER BY ordinal_position
  `);

  const columns: SchemaColumn[] = [];
  for (let i = 0; i < colResult.numRows; i++) {
    columns.push({
      name: String(colResult.getChild('column_name')?.get(i) ?? ''),
      type: String(colResult.getChild('data_type')?.get(i) ?? ''),
    });
  }

  // Get row count
  const countResult = await conn.query(`SELECT COUNT(*) as cnt FROM "${tableName}"`);
  const rowCount = Number(sanitizeValue(countResult.getChild('cnt')?.get(0) ?? 0));

  // Get sample rows (first 5)
  const sampleResult = await conn.query(`SELECT * FROM "${tableName}" LIMIT 5`);
  const sampleRows: Record<string, unknown>[] = [];
  const sampleCols = sampleResult.schema.fields.map(f => f.name);
  for (let i = 0; i < sampleResult.numRows; i++) {
    const row: Record<string, unknown> = {};
    for (const col of sampleCols) {
      const colData = sampleResult.getChild(col);
      if (colData) {
        row[col] = sanitizeValue(colData.get(i));
      }
    }
    sampleRows.push(row);
  }

  return { columns, rowCount, sampleRows };
}

/**
 * Check if the user_data table exists (i.e., a file has been loaded).
 */
export async function hasUserData(): Promise<boolean> {
  if (!conn) return false;
  try {
    const result = await conn.query(`
      SELECT COUNT(*) as cnt 
      FROM information_schema.tables 
      WHERE table_name = 'user_data'
    `);
    return Number(result.getChild('cnt')?.get(0) ?? 0) > 0;
  } catch {
    return false;
  }
}

/**
 * Drop the user_data table and clean up.
 */
export async function clearData(): Promise<void> {
  if (!conn) return;
  try {
    await conn.query('DROP TABLE IF EXISTS user_data');
    console.log('[DuckDB] ✓ user_data table dropped');
  } catch (err) {
    console.error('[DuckDB] Failed to clear data:', err);
  }
}

/**
 * Drop a specific set of tables (used when clearing uploaded files).
 */
export async function dropTables(tableNames: string[]): Promise<void> {
  if (!conn) return;
  for (const name of tableNames) {
    try {
      await conn.query(`DROP TABLE IF EXISTS "${name.replace(/"/g, '""')}"`);
    } catch (err) {
      console.error(`[DuckDB] Failed to drop table "${name}":`, err);
    }
  }
  console.log(`[DuckDB] ✓ Dropped ${tableNames.length} table(s)`);
}

/**
 * Fully dispose of the DuckDB instance.
 * Call this only on page unmount if needed.
 */
export async function disposeDuckDB(): Promise<void> {
  if (conn) {
    await conn.close();
    conn = null;
  }
  if (db) {
    await db.terminate();
    db = null;
  }
  initialized = false;
  initializing = null;
  console.log('[DuckDB] ✓ Disposed');
}
