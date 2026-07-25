"""
Validates the JSON actions returned by GPT.
Ensures all action names are in the frozen 15-action list and required params exist.

NOTE: GPT-4o mini generates the actions structure inconsistently, especially for
large payloads like append_rows. This validator normalizes all known malformed
shapes before validation so execution is not blocked by structural quirks.

Known GPT-4o mini structural mistakes this validator handles:
  1. actions is a dict  { "append_rows": {"rows": [...]} }   instead of array
  2. rows at action level { "name": "append_rows", "rows": [...] } instead of params
  3. params missing entirely — all keys at action level
"""

ALLOWED_ACTIONS = {
    # Tier 1 — Direct operations
    "set_cell":          {"required": ["cell", "value"]},
    "set_range":         {"required": ["range", "values"]},
    "insert_row":        {"required": ["index", "count"]},
    "delete_row":        {"required": ["index", "count"]},
    "insert_column":     {"required": ["index", "count"]},
    "delete_column":     {"required": ["index", "count"]},
    "apply_formula":     {"required": ["cell", "formula"]},
    "rename_header":     {"required": ["index", "value"]},
    "clear_range":       {"required": ["range"]},
    "rename_sheet":      {"required": ["name"]},
    "create_sheet":      {"required": ["name"]},  # headers is optional
    # Tier 2 — Bulk conditional (executed by frontend against all rows)
    "delete_rows_where":    {"required": ["column", "operator", "value"]},
    "set_cells_where":      {"required": ["column", "operator", "value", "target_column", "new_value"]},
    "highlight_rows_where": {"required": ["column", "operator", "value", "color"]},
    "clear_rows_where":     {"required": ["column", "operator", "value"]},
    "delete_columns_where": {"required": ["header_names"]},
    "delete_empty_columns": {"required": []},  # no params needed
    # Chat file upload action
    "append_rows":          {"required": ["rows"]},
    # Facade-backed actions (re-enabled 2026-07-11 — real implementations now)
    "sort_range":           {"required": ["column"]},          # order optional (asc default)
    "remove_duplicates":    {"required": []},                  # columns optional (all by default)
    "format_cells":         {"required": ["range"]},           # bold/italic/underline/font_color/background_color/font_size optional
    "freeze_row":           {"required": []},                  # count optional (1 by default, 0 = unfreeze)
    "merge_cells":          {"required": ["range"]},           # direction optional (all|across|vertical)
    # Server-side tools — resolved in ai.py, never sent to the frontend.
    # get_product_help: topic optional (missing/unknown → full reference).
    # run_sql: 'queries' is a list of {purpose, sql}; each sql is validated as
    # a single read-only SELECT in projection.py before it ever executes.
    # Replaced read_range/aggregate/count_rows_where/list_empty_columns/
    # inspect_column on 2026-07-19 (decisions.md D1).
    "get_product_help":     {"required": []},
    "run_sql":              {"required": ["queries"]},
}

# Tool actions ai.py resolves server-side; they must never reach the client.
SERVER_SIDE_TOOLS = {"get_product_help", "run_sql"}

# Actions with no implementation. Reported as "not supported" instead of
# silently swallowed if the model emits one. (sort/dedupe/format/freeze/merge
# were re-enabled 2026-07-11 with real facade implementations.)
UNSUPPORTED_ACTIONS = {
    "copy_rows_where",
}


def _normalize_run_sql(params: dict) -> dict:
    """Coerce the shapes models actually emit for run_sql into one canonical
    {"queries": [{"purpose": str, "sql": str}]}.

    Same rationale as _normalize_actions: a structurally sloppy but SEMANTICALLY
    correct query must not be dropped. Handled: a bare {"sql": ...}, a single
    query dict instead of a list, and a list of plain SQL strings.
    """
    queries = params.get("queries")

    # {"sql": "SELECT ..."} — single-query shorthand, no list at all
    if queries is None and params.get("sql"):
        queries = [{"purpose": params.get("purpose") or "query", "sql": params["sql"]}]
    # {"queries": {...}} or {"queries": "SELECT ..."} — not yet a list
    if isinstance(queries, (dict, str)):
        queries = [queries]
    if not isinstance(queries, list):
        return params

    normalized = []
    for q in queries:
        if isinstance(q, str):
            normalized.append({"purpose": "query", "sql": q})
        elif isinstance(q, dict) and q.get("sql"):
            normalized.append({
                "purpose": str(q.get("purpose") or "query"),
                "sql": str(q["sql"]),
            })
    return {**params, "queries": normalized}


def _normalize_actions(raw_actions) -> list:
    """
    Normalize the raw actions value into a canonical list of
    { name: str, params: dict } objects, regardless of how GPT structured it.

    Handles three malformed shapes GPT-4o mini produces:

    Shape A — correct:
      [ { "name": "append_rows", "params": { "rows": [...] } } ]

    Shape B — rows at action level (params wrapper missing):
      [ { "name": "append_rows", "rows": [...] } ]

    Shape C — actions is a dict instead of array:
      { "append_rows": { "rows": [...] } }
    """
    # Shape C: actions is a dict → convert to list
    if isinstance(raw_actions, dict):
        normalized = []
        for action_name, action_body in raw_actions.items():
            if isinstance(action_body, dict):
                # Check if action_body looks like params directly (has known param keys)
                # vs. being a nested { "params": {...} } wrapper
                if "params" in action_body and isinstance(action_body["params"], dict):
                    normalized.append({"name": action_name, "params": action_body["params"]})
                else:
                    normalized.append({"name": action_name, "params": action_body})
            else:
                normalized.append({"name": action_name, "params": {}})
        print(f"[Validator] Normalized actions from dict to list: {[a['name'] for a in normalized]}")
        return normalized

    if not isinstance(raw_actions, list):
        return []

    normalized = []
    for action in raw_actions:
        if not isinstance(action, dict):
            continue

        name = action.get("name")
        if not name:
            continue

        params = action.get("params", {})
        if not isinstance(params, dict):
            params = {}

        # Shape B: params keys are at action level, not inside "params"
        # Detect this by checking if known required params exist at action level
        if name in ALLOWED_ACTIONS:
            for required_param in ALLOWED_ACTIONS[name]["required"]:
                if required_param not in params and required_param in action:
                    params[required_param] = action[required_param]
                    print(f"[Validator] Normalized '{required_param}' from action level → params for '{name}'")

        if name == "run_sql":
            # Also catch a bare {"name": "run_sql", "sql": "..."} at action level
            if "sql" not in params and isinstance(action.get("sql"), str):
                params["sql"] = action["sql"]
            params = _normalize_run_sql(params)

        normalized.append({"name": name, "params": params})

    return normalized


def validate_actions(gpt_response: dict) -> dict:
    """
    Validate the GPT response structure and action names/params.

    Args:
        gpt_response: Parsed JSON from GPT

    Returns:
        The validated response dict (same structure, safe to use)

    Raises:
        ValueError: If validation fails with a user-friendly message
    """
    # Must have 'explanation'
    if "explanation" not in gpt_response:
        gpt_response["explanation"] = "Actions executed."

    if "actions" not in gpt_response:
        raise ValueError("GPT response missing 'actions' field. Try rephrasing your request.")

    # Normalize actions into canonical list form regardless of GPT's structural quirks
    actions = _normalize_actions(gpt_response["actions"])

    # Validate each normalized action. Anything dropped is REPORTED, not
    # silently swallowed — the frontend shows dropped actions as failed chips
    # so the user is never told "done" for an action that never ran.
    validated_actions = []
    dropped_actions = []
    for action in actions:
        name = action.get("name")
        params = action.get("params", {})

        if not name:
            continue

        if name in UNSUPPORTED_ACTIONS:
            print(f"[Validator] Dropping unsupported action: {name}")
            dropped_actions.append({"name": name, "reason": "not supported yet"})
            continue

        if name not in ALLOWED_ACTIONS:
            print(f"[Validator] Dropping unknown action: {name}")
            dropped_actions.append({"name": name, "reason": "unknown action"})
            continue

        # Check required params
        schema = ALLOWED_ACTIONS[name]
        missing = [p for p in schema["required"] if p not in params]
        if missing:
            print(f"[Validator] Action '{name}' still missing params after normalization: {missing} — dropping")
            dropped_actions.append({"name": name, "reason": f"missing params: {', '.join(missing)}"})
            continue

        validated_actions.append({"name": name, "params": params})

    # Optional model-written checklist — surfaced to the user for transparency
    raw_plan = gpt_response.get("plan")
    plan = [str(p)[:120] for p in raw_plan[:6]] if isinstance(raw_plan, list) else []

    return {
        "explanation": gpt_response["explanation"],
        "actions": validated_actions,
        "dropped_actions": dropped_actions,
        "plan": plan,
    }
