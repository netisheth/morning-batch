"""Every business rule the cafe can change, in one place."""

# Orders
ORDERS_PER_DAY = {"morning": 1, "midday": 1}   # counted per delivery day
REPLACEMENTS_COUNT_TOWARD_LIMIT = False        # a canceled order is not the cafe's fault

# Transfers between cafes
TRANSFER_COST = 12.00            # dollars per trip, between any two cafes
TRANSFERS_PER_DAY = 3
ALLOW_MOVING_BACK = False        # stops stock bouncing between two cafes

# Approvals
APPROVAL_MINUTES = 30            # evening orders use the supplier's cutoff instead
REJECTED_CHANGE_NEEDED = 0.20    # ask again only if the quantity changed this much

# Missing stock counts
UNRECORDED_WASTE = 2             # units taken off an estimate, to be cautious

# How to read the demand table: low and high are these percentiles
LOW_PERCENTILE = 0.10
HIGH_PERCENTILE = 0.90

# Used by the timers from step 3 onward; nothing reads these yet
TRANSFER_CHECK_TIMES = ["11:00", "14:00"]
REMINDER_MINUTES_BEFORE_CUTOFF = 15

# The agent
MODEL = "anthropic/claude-haiku-5.5"   # any OpenRouter model that supports tools
REASONING_EFFORT = "medium"            # how much the model thinks: low, medium or high
MAX_REPLY_TOKENS = 8000                # per reply, including its thinking
MAX_TOOL_CALLS = 20                    # then the run stops and hands over to the manager
