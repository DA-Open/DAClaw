"""One bounded, read-only projection contract for tabular and application collections."""


def validate_view(plan, tables, columns, *, max_fields=5, max_rows=10):
    if not isinstance(plan, dict) or set(plan) != {"table", "fields", "order_by", "descending", "limit"}:
        raise ValueError("unsupported collection request")
    fields = plan["fields"]
    if (plan["table"] not in tables or plan["order_by"] not in columns
            or not isinstance(fields, list) or not 1 <= len(fields) <= max_fields
            or any(field not in columns for field in fields)
            or type(plan["descending"]) is not bool or type(plan["limit"]) is not int
            or not 1 <= plan["limit"] <= max_rows):
        raise ValueError("unsupported collection view")
    return plan


def project_rows(rows, plan, tables, columns):
    view = validate_view(plan, tables, columns)
    ordered = sorted(rows, key=lambda row: row[view["order_by"]], reverse=view["descending"])
    return [{field: row[field] for field in view["fields"]} for row in ordered[:view["limit"]]]
