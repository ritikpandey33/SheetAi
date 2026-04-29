"""
Template definitions for SheetAI.
Each template defines the column headers that will be pre-filled
when a user creates a sheet from the Dashboard.
"""

TEMPLATES: dict = {
    "medical_billing": {
        "name": "Medical Billing",
        "columns": [
            "Patient Name", "Date of Service", "Procedure Code (CPT)",
            "Diagnosis Code (ICD-10)", "Insurance Provider", "Amount Billed", "Status"
        ],
    },
    "inventory_report": {
        "name": "Inventory Report",
        "columns": [
            "Item Name", "SKU", "Qty in Stock",
            "Reorder Level", "Unit Price", "Supplier", "Last Updated"
        ],
    },
    "invoice_tracker": {
        "name": "Invoice Tracker",
        "columns": [
            "Invoice #", "Client Name", "Issue Date",
            "Due Date", "Amount", "Status", "Notes"
        ],
    },
    "crm": {
        "name": "CRM / Contacts",
        "columns": [
            "Company", "Contact Name", "Email",
            "Phone", "Lead Status", "Last Contacted", "Notes"
        ],
    },
    "hr_records": {
        "name": "HR Records",
        "columns": [
            "Employee Name", "Department", "Role",
            "Start Date", "Salary", "Status", "Manager"
        ],
    },
    "expense_tracker": {
        "name": "Expense Tracker",
        "columns": [
            "Date", "Category", "Description",
            "Amount", "Paid By", "Approved", "Receipt URL"
        ],
    },
}


def build_template_sheet_data(template_id: str) -> dict:
    """
    Build a minimal Univer-compatible sheet_data JSON with
    the template's column headers pre-filled in the first row.
    """
    template = TEMPLATES.get(template_id)
    if not template:
        raise ValueError(f"Unknown template: {template_id}")

    columns = template["columns"]
    num_cols = len(columns)

    # Build cellData for row 0 (header row)
    cell_data: dict = {}
    header_row: dict = {}
    for col_index, col_name in enumerate(columns):
        header_row[col_index] = {
            "v": col_name,
            "s": {
                "bl": 1,  # bold
                "bg": {"rgb": "#F3F4F6"},
                "bd": {
                    "b": {"s": 1, "cl": {"rgb": "#D1D5DB"}}
                }
            }
        }
    cell_data[0] = header_row

    return {
        "id": "sheet-1",
        "name": template["name"],
        "cellData": cell_data,
        "rowCount": 100,
        "columnCount": max(num_cols, 26),
    }
