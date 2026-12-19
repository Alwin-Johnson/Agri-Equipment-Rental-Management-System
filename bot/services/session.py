"""Draft state shared by the bot's operator conversations."""

OPERATOR_DRAFT_KEYS = (
    "op_start", "op_complete", "op_breakdown", "op_location", "op_diesel", "op_tool_out", "op_tool_in",
)


def clear_operator_drafts(context):
    for key in OPERATOR_DRAFT_KEYS:
        context.user_data.pop(key, None)
