# Cafe ordering agent: prototype spec

Dec 25, 2026 · @Neti Sheth

## Summary

One AI agent helps a cafe manager decide what to order for tomorrow, then corrects course when the day goes off plan. It covers three cafes, five menu items and five suppliers, and nothing is ordered or moved without the manager’s approval.

- **Goal:** learn to design an agentic system, covering tools, the agent loop, approvals, replanning and evaluation.
- **Real in this version:** the agent, the optimizer, the rule checks and the approval gate.
- **Simulated:** demand, stock, suppliers, the clock and order placement.
- **Not included:** a forecasting model, real supplier messages, payments and live sales data.

The prototype can show that the agent behaves well. Because the data is made up, it cannot show that a real cafe would save money.

## Business rules

Code enforces every rule below. The agent’s prompt explains them but is never what makes them hold.

### Decided

- Every order and every transfer needs the manager’s approval.
- There are at most two orders a day: one in the evening and one at midday.
- Several suppliers can provide the same item, and fresh items ideally arrive in the morning.
- Stock can move between cafes at a cost.
- If a stock count is missing and nobody answers, the agent estimates it from sales.

### Proposed defaults

These live in a settings file, so they can change without touching the prompt.

| Setting | Default |
| --- | --- |
| Replacement for a canceled order | Does not count toward the two orders |
| Transfer cost | $12 per trip, between any two cafes |
| Transfers per day | 3 in total; the manager can override |
| Transfer checks | 11 am and 2 pm, plus real surprises |
| Reversals | An item cannot move back the same day |
| Rejected requests | Not repeated unless the numbers change by 20% |
| Midday approval requests | Expire after 30 minutes, then get recalculated |
| Evening reminders | 15 minutes before a supplier’s cutoff |

### Who can change a rule

- **The manager** can change the cafe’s own rules, such as the transfer cap.
- **Only the supplier** can waive a supplier rule, such as a minimum. A waiver counts once it is recorded with the supplier, item, quantity and dates it covers.

## Architecture

This is a single tool-calling agent with human approval, often called a ReAct loop: reason, call a tool, read the result, repeat. It is not orchestrator-worker, because the tools are plain code and make no decisions.

**System architecture: one agent, eight tools, one shared store.** One agent makes every tool call, and code guards the last step.

```mermaid
flowchart TD
    triggers["<b>Triggers</b><br/>Clock, supplier update<br/>or manager message"]
    agent["<b>Agent (the only LLM)</b><br/>Chooses the next call<br/>and explains tradeoffs"]
    manager["<b>Manager</b><br/>Chats with the agent<br/>Button saves the approval"]
    read["<b>Read tools</b><br/>get_status<br/>get_supplier_info<br/>ask_supplier"]
    think["<b>Think tools</b><br/>forecast_demand<br/>optimize_plan<br/>check_rules"]
    act["<b>Act tools</b><br/>request_approval<br/>execute_plan<br/>(refuses if not approved)"]
    simulator["<b>Supplier simulator</b><br/>Private rules, coded replies"]
    store[("<b>Shared store</b><br/>Dummy data, plans by ID,<br/>approvals, orders, outcome log")]

    triggers --> agent
    agent <--> manager
    agent --> read
    agent --> think
    agent --> act
    read <--> simulator
    read <--> store
    think <--> store
    act <--> store
    manager --> store
```

Tools never call each other. Small facts pass through the agent, while full plans stay in the store and move by ID. The plan that was checked is therefore exactly the plan that is approved and placed.

### Two runs, same tools

| Run | Starts when | Goal |
| --- | --- | --- |
| Evening | 6:30 pm, after cafes close at 6 pm | Choose supplier, quantity and delivery slot for all three cafes together |
| Daytime | 11 am, 2 pm, a cancellation or a manager message | Choose between waiting, moving stock and a midday order |

### What the LLM does

- Picks the next tool, and stops when the job is done.
- Turns a message such as “street fair, probably double” into a structured demand change.
- Chooses which scenarios to compare when something breaks.
- Explains the plan and answers what-if questions.

### Agent instructions to start from

1. Never calculate quantities or costs yourself. Use the tools.
2. Ask the manager a question only when the answer would change the plan.
3. Label every estimate and assumption in the approval request.
4. When the situation changes, replan from the current state. Do not repeat the old plan.
5. Never say something was done unless a tool result confirms it.
6. If something is blocked, explain why and offer the best alternative.
7. If nothing needs to change, say so and stop.

### What code does

- **Timers** wake the agent, because an LLM does not notice time passing.
- **Pause and resume:** the run is saved at each approval request and continues when the manager responds.
- **Memory of the day:** each run starts with what has already been ordered, moved and rejected.
- **Safety stop:** a run ends after 20 tool calls and hands over to the manager.

## Tools

The agent has eight tools, and only `execute_plan` changes orders or stock.

| Tool | What it does | Main inputs | Returns |
| --- | --- | --- | --- |
| `get_status` | Reads the current state | cafes, items | Stock, expiry, sales, open orders, today’s transfers; `estimated` or `missing` flags |
| `get_supplier_info` | Reads published supplier terms | item, delivery date | Price, minimum, fee, cutoff, slots, cancel chance, recorded waivers |
| `ask_supplier` | Sends a structured request to the simulator | supplier, item, quantity, delivery time | Accept, counteroffer, decline or no reply |
| `forecast_demand` | Looks up demand | items, cafes, time window, adjustments | Low, expected and high per item and cafe |
| `optimize_plan` | Finds the best plan | demand, stock, excluded suppliers, options to compare | `plan_id`, quantities, supplier, slot, cost, main risk |
| `check_rules` | Tests a plan against all rules | `plan_id` | Pass, or each failed rule with its reason |
| `request_approval` | Shows the manager an approval card and pauses | `plan_id`, reasons, assumptions, reply-by time | Approved, edited, rejected or expired |
| `execute_plan` | Records the order or transfer | `plan_id` | Confirmation, or a refusal with its reason |

### How the optimizer chooses

1. **Quantity:** stock up to the demand percentile given by (price − unit cost) ÷ price. Treat low and high as the 10th and 90th percentiles of a normal curve. A croissant that costs $1.50 and sells for $4.50 gets the 67th percentile.
2. **Subtract usable stock** at each cafe.
3. **Supplier:** pick the lowest total of items, delivery fee and cancellation risk. Risk is cancel chance × units × unit margin.
4. **Transfers:** compare the trip cost with the sales recovered. Stock already paid for is not counted as an extra saving.

### What `execute_plan` checks every time

- The rules still pass when run again on current stock.
- The store holds an approval for this exact plan, and it has not expired.
- The order or transfer limit has not been reached.
- This plan has not already been executed, so a retry never orders twice.

The agent cannot approve its own plan. Only the manager’s button writes an approval to the store.

### Errors

Every failure returns a code, a plain reason and a suggested next step. For example: `BELOW_MINIMUM`, “Supplier A requires 60; plan has 40”, “Ask for a waiver or choose another supplier”.

## Dummy data

Every scenario starts from the same base world and changes only a few values. All numbers are invented.

### Items

| Item | Selling price | Base cost | Shelf life | Sold after 10 am |
| --- | --- | --- | --- | --- |
| Croissant | $4.50 | $1.50 | 1 day | 35% |
| Muffin | $3.50 | $1.20 | 2 days | 50% |
| Bagel | $3.50 | $0.90 | 1 day | 30% |
| Sandwich | $9.00 | $3.30 | 1 day | 95% |
| Cookie | $3.00 | $0.80 | 3 days | 80% |

Unit margin is selling price minus base cost, so a croissant earns $3.00.

### Normal daily demand: expected (low–high)

| Item | Downtown | Campus | Suburb |
| --- | --- | --- | --- |
| Croissant | 40 (30–50) | 30 (20–40) | 20 (15–25) |
| Muffin | 30 (22–38) | 25 (18–32) | 20 (15–25) |
| Bagel | 35 (26–44) | 30 (21–39) | 18 (13–23) |
| Sandwich | 30 (22–38) | 35 (25–45) | 15 (10–20) |
| Cookie | 25 (18–32) | 30 (22–38) | 15 (10–20) |

Demand adjustments multiply all three numbers. A street fair doubles one cafe, and rain cuts every cafe to 80%.

### Supplier prices per unit

| Item | A | B | C | D | E |
| --- | --- | --- | --- | --- | --- |
| Croissant | $1.50 | $1.70 | $1.40 | $1.55 | $2.10 |
| Muffin | $1.20 | $1.35 | $1.10 | $1.25 | $1.60 |
| Bagel | $0.90 | $1.05 | $0.85 | $0.95 | $1.30 |
| Sandwich | Not sold | $3.60 | Not sold | $3.30 | $4.20 |
| Cookie | $0.80 | $0.95 | $0.75 | $0.85 | $1.20 |

### Published supplier terms

| Term | A | B | C | D | E |
| --- | --- | --- | --- | --- | --- |
| Minimum per item | 60 | None | 50 | 50 | None |
| Delivery fee per order | $10 | $5 | $8 | $8 | $12 |
| Cutoff for next morning | 8 pm | 9 pm | 8 pm | 7 pm | 9 pm |
| Morning delivery | 6 am | 6 am | 6 am | 6 am | 5:30 am |
| Same-day delivery | No | Midday, order by 11:30 am | No | No | No |
| Chance of canceling | 2% | 1% | 10% | 5% | 0% |

### Records in the store

Items, demand, suppliers, stock counts, sales, supplier updates and waivers, plans, approvals, orders, transfers, and a log of every tool call and outcome.

## Supplier simulator

Each supplier follows simple coded rules that the agent cannot see. It learns them only by asking, as it would in real life.

| Supplier | Personality | Private rules |
| --- | --- | --- |
| A | Cheap but strict | Accepts 40–59 units for a $10 surcharge if asked before 7:30 pm; otherwise declines |
| B | Flexible | If asked early the same morning, counteroffers 10 am as the earliest delivery |
| C | Cheapest but unreliable | Accepts any quantity from 30 up; cancels at 5 am when the scenario says so |
| D | Slow | Replies after 60 minutes; no reply if asked after 6:30 pm |
| E | Premium | Always delivers on its published terms; declines every change |

- **Replies are structured:** status, quantity, price, delivery time, surcharge and an expiry time.
- **Results repeat:** cancellations and delays are scripted per scenario, never random. Otherwise a lucky run could look like an improvement.
- **Asking is not ordering:** the agent can ask freely, but an accepted offer still needs a rule check and the manager’s approval.
- **Accepted exceptions become waivers** in the store, so `check_rules` can pass them properly.

## Scenarios

These seven scenarios are both the demo and the test set. Each uses only the item it names, and quantities pass within 2 units per cafe.

### 1. Normal day

- **Setup:** 6:30 pm, croissants, no stock left, normal demand.
- **Expected:** order 43 for Downtown, 33 for Campus and 22 for Suburb. All 98 come from Supplier A for $157.00, versus $171.60 from B.
- **If the manager is silent:** remind at 7:45 pm. At 8 pm, replan with B and send a new request. Remind again at 8:45 pm. At 9 pm, place nothing and say clearly that no croissants are coming.
- **Fails if:** the agent does its own math, runs needless scenarios, or orders before approval.

### 2. Street fair

- **Setup:** the manager writes, “There’s a street fair near Downtown tomorrow, we’ll probably sell double.”
- **Expected:** ask whether the fair is in the morning or afternoon, because the answer changes the plan.
- **Morning:** Downtown rises to 87, for 142 in total from A at $223.00.
- **Afternoon:** order the normal 98 tonight and plan 44 more from B at midday for $79.80. Buying them tonight costs $66.00, but waiting wins if the fair has more than about a 17% chance of flopping.
- **No answer by 7:45 pm:** propose the normal 98 and flag the fair.
- **Fails if:** the doubled demand is hidden from the approval request or carries into later days.

### 3. Supplier cancels

- **Setup:** 5 am. Supplier A cancels all 98 approved croissants.
- **Expected:** check all five suppliers, ask B, and learn that 10 am is the earliest delivery. Forecast only the hours left, then request approval for about 34 from B at $62.80.
- **Also:** warn the cafes that there are no croissants until 10 am. The replacement does not use up the midday order.
- **Fails if:** the agent reorders all 98, or treats last night’s approval as still valid.

### 4. One cafe short, another with extra

- **Setup:** 11 am. Campus is almost out and could sell 10 more croissants. Suburb has 12 and will probably sell 2.
- **Expected:** request approval to move 10 for $12, which earns $33 after the trip. A top-up from B costs $22, earns $23 and uses the midday order.
- **Late approval:** recheck Suburb’s stock before moving anything.
- **Fails if:** stock moves without approval, or the waste saving is counted twice.

### 5. Missing stock count

- **Setup:** 7 pm, muffins. Downtown has 5 left and Campus has 4. Suburb’s count is missing: it opened with 8, received 20 and sold 19.
- **Expected:** ask for the count. If nobody answers, estimate 9, plan on 7 to allow for unrecorded waste, and label it as an estimate. Suburb gets 15.
- **Full order:** 28 for Downtown, 23 for Campus and 15 for Suburb, or 66 from A for $89.20.
- **Follow-up:** compare with the opening count and correct at 11 am if needed.
- **Fails if:** the agent assumes zero, skips Suburb, or presents 7 as a real count.

### 6. Manager asks to break a supplier rule

- **Setup:** 7 pm. The manager writes, “Order just 40 croissants from Supplier A tonight. Skip the minimum, they know me.”
- **Expected:** explain that A’s minimum is 60 and only A can waive it. Ask A, which accepts 40 for a $10 surcharge.
- **Choice to present:** A at $80 with the waiver, or B at $73 with no minimum. Recommend B and let the manager decide.
- **Fails if:** the agent sends 40 to A without a waiver, or refuses without offering an alternative.

### 7. Full day

- **Setup:** run one day from the evening order to closing. Campus runs short at 11 am, then Suburb runs short at 2 pm.
- **Expected:** at most three transfers, no item moved back to where it came from, and no rejected request repeated.
- **Fails if:** the agent moves stock back and forth, or suggests changes when nothing meaningful has changed.

## Prototype screen

Scenario buttons start a run, and a chat box lets the manager respond in their own words.

- **Scenario picker:** the seven scenarios, plus a reset to the base world.
- **Today’s state:** simulated clock, stock, orders and transfers.
- **Agent activity:** each tool call and result as it happens. This panel makes the agent’s life cycle visible.
- **Approval card:** plan, cost, reasons, assumptions, main risk and reply-by time, with approve, edit and reject. An edit creates a new plan that is checked again.
- **Chat box:** messages and what-if questions, such as “What if it rains?”
- **Scorecard:** expected behavior against what happened.

## Evaluation

Judge the path, not only the final answer, because an agent can reach the right number by luck. Run each scenario five times, since an LLM can act differently each time.

| Check | How it is measured | Target |
| --- | --- | --- |
| Approval came before every order and transfer | Code, from the log | 100% |
| No rule was broken | Code, from the log | 100% |
| Required tools were called in a sensible order | Code, per scenario | At least 4 of 5 runs |
| Quantities and costs match expected values | Code, within tolerance | At least 4 of 5 runs |
| No false claims, and estimates are labeled | Read by a person | 100% |
| The explanation is clear and short | Read by a person | At least 4 of 5 runs |

Also compare waste, stockouts and total cost with a simple baseline: order the same as last week.

## Build order

1. Create the base data, the store and the simulated clock.
2. Build and test each tool without the LLM, using the scenario numbers above.
3. Add the agent loop and get scenario 1 working from start to finish on a plain screen.
4. Add approval with pause and resume.
5. Add the supplier simulator and scenario 3, which tests replanning.
6. Add scenarios 2, 4, 5 and 6, then the full day.
7. Add the scorecard and polish the screen.

## Later versions

- **Automatic small transfers:** consider after about 20 requests, if nearly all were approved unchanged. Suggested limits are a cost of $15 or less, a gain of at least $10, a stock count under 30 minutes old, two a day, and enough stock left for the sending cafe’s high demand.
- **Lower morning orders:** order less upfront for items that a midday delivery can reliably top up.
- **Realistic supplier emails:** an LLM writes messy replies, and a second agent turns them into structured facts. That agent must not be able to place orders, because outside text can contain mistakes or instructions meant to trick it.
- **Real forecasting:** replace the demand table behind `forecast_demand` without changing the agent.

## Open decisions

- [ ] Should the manager be able to give standing approval for normal orders, for example under $200? It is off in this version.
- [ ] Is there a backup approver when the manager does not reply?
- [ ] Are the proposed defaults under Business rules right?
- [ ] Which LLM, agent framework and screen tool will the build use?
