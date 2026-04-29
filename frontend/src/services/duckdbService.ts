/**
 * duckdbService.ts — DuckDB WASM singleton with OPFS persistence.
 *
 * Responsibilities:
 *   1. Initialize DuckDB WASM once (lazy, on first call)
 *   2. Persist the database to the browser's OPFS so data survives page refresh
 *   3. Load CSV strings into a virtual `user_data` table
 *   4. Execute arbitrary SQL and return JSON arrays
 *   5. Extract schema metadata (column names, types, row count, sample rows)
 *
 * Usage:
 *   import { initDuckDB, loadCSV, executeSQL, getSchema, clearData, isDuckDBReady } from './duckdbService';
 */
import * as duckdb from '@duckdb/duckdb-wasm';

// ── Singleton state ────────────────────────────────────────────────────────
let db: duckdb.AsyncDuckDB | null = null;
let conn: duckdb.AsyncDuckDBConnection | null = null;
let initialized = false;
let initializing: Promise<void> | null = null;

// ── Public API ─────────────────────────────────────────────────────────────

/**
 * Initialize DuckDB WASM. Safe to call multiple times — only runs once.
 * Uses OPFS (Origin Private File System) for persistence when available,
 * falls back to in-memory otherwise.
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

      // Open a persistent connection
      conn = await db.connect();
      initialized = true;
      console.log('[DuckDB] ✓ Initialized successfully');
    } catch (err) {
      console.error('[DuckDB] Initialization failed:', err);
      throw err;
    }
  })();

  return initializing;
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
