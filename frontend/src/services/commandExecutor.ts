/**
 * commandExecutor.ts — Pure JSON-to-Univer mapper.
 * 
 * One job only: receive a JSON action array, call the matching
 * univerAdapter method for each. That is all it does.
 * 
 * No logic. No decisions. No data processing.
 * Just: JSON in → Univer API call out.
 * 
 * If you ever think "I need to add logic to the executor" — stop.
 * That logic belongs in the FastAPI backend.
 */
import type { Univer } from '@univerjs/core';
import { executeAction } from './univerAdapter';

export interface ActionItem {
  name: string;
  params: Record<string, any>;
}

export interface ExecutionResult {
  total: number;
  succeeded: number;
  failed: number;
  results: { action: string; success: boolean; error?: string }[];
}

/**
 * Execute an array of actions against the Univer instance.
 * Catches failures per-action — one bad action does not crash the rest.
 */
export function executeActions(
  univer: Univer,
  actions: ActionItem[]
): ExecutionResult {
  const results: ExecutionResult['results'] = [];

  for (const action of actions) {
    try {
      const success = executeAction(univer, action.name, action.params);
      results.push({ action: action.name, success });
    } catch (e: any) {
      console.error(`[Executor] Action '${action.name}' threw:`, e);
      results.push({
        action: action.name,
        success: false,
        error: e.message,
      });
    }
  }

  return {
    total: actions.length,
    succeeded: results.filter((r) => r.success).length,
    failed: results.filter((r) => !r.success).length,
    results,
  };
}
