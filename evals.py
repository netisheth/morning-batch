"""Run the agent on the test cases and score it.

    .venv/bin/python evals.py baseline               every case once
    .venv/bin/python evals.py baseline --repeats 5   every case five times
    .venv/bin/python evals.py try1 --case rejected   one case

Results go to eval_results/<name>/. This calls the real LLM, so it costs a little.
"""
import argparse
import csv
import hashlib
import json
import math
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import agent
import manager
import settings
import store
import tracing
from cases import CASES

RESULTS = Path(__file__).parent / "eval_results"
AT_ONCE = 5            # runs at the same time; most of the time is spent waiting for the LLM
UNITS_TOLERANCE = 2    # per cafe, from the spec
COST_TOLERANCE = 0.05  # 5%, because a unit or two either way changes the cost slightly

# The share of runs that must pass each score, from the spec's evaluation table
PASS_BARS = {"right_outcome": 0.8, "sensible_path": 0.8, "approval_first": 1.0}


# ---------- Running one case ----------

def run_case(case, ask_model, run_name="test", repeat=1):
    """Play one case from start to finish in its own world. Returns everything worth scoring."""
    with tempfile.TemporaryDirectory() as folder:
        db = str(Path(folder) / "eval.db")
        store.reset_store(db, case["scenario"])
        if "at" in case:
            store.advance_clock(db, case["at"])

        messages = agent.start_conversation(case["message"])
        llm_calls, problems = [], []

        def show(kind, details):
            if kind == "problem":
                problems.append(details)

        started = time.time()
        # One trace per case. The LLM and tool calls inside it become its child steps.
        with tracing.step("chain", case["id"], {"message": case["message"], "manager": case["manager"]},
                          case_id=case["id"], case_type=case["type"], repeat=repeat, run_name=run_name,
                          **versions()) as finish:
            ending = play(case, db, messages, measured(ask_model, llm_calls), show)
            run = {"case": case["id"], "type": case["type"], "repeat": repeat, "ending": ending,
                   "problems": problems, "steps": path_of(messages), "messages": messages[1:],
                   "seconds": round(time.time() - started, 1),
                   "cost": sum(call["cost"] for call in llm_calls),
                   "tokens": sum(call["tokens"] for call in llm_calls), "llm_calls": len(llm_calls),
                   **read_store(db)}
            run["scores"] = score(case, run)
            finish({"orders": run["orders"], "said": said(run)}, expected=str(case["orders"]),
                   ending=ending, **run["scores"])
        return run


def play(case, db, messages, ask_model, show):
    """The loop, plus a manager who follows the script in the case."""
    ending = agent.run_agent(db, messages, ask_model, show)
    for move in case["manager"]:
        if ending == "stopped":
            break
        if move in ("approve", "reject"):
            plan_id = waiting_plan(db)
            if plan_id is None:
                break      # nothing to press: the agent never asked. The scores will show it.
            getattr(manager, move)(db, plan_id)      # manager.approve or manager.reject
            agent.tell_agent_manager_answered(messages, plan_id)
        else:
            messages.append({"role": "user", "content": move})
        ending = agent.run_agent(db, messages, ask_model, show)
    return ending


def measured(ask_model, llm_calls):
    """The same LLM, but each call is traced and its cost and tokens are written down."""
    def ask(messages):
        # list() takes a copy, because the conversation keeps growing after this call
        with tracing.step("llm", settings.MODEL, {"messages": list(messages)}) as finish:
            reply = ask_model(messages)
            read, wrote = reply.get("tokens", (0, 0))
            cost = reply.get("cost", 0)
            llm_calls.append({"cost": cost, "tokens": read + wrote})
            finish(reply.get("message") or {"problem": reply["problem"]},
                   usage={"input_tokens": read, "output_tokens": wrote, "total_tokens": read + wrote,
                          "total_cost": cost})
        return reply
    return ask


# ---------- What happened ----------

def path_of(messages):
    """[{tool, inputs, result}] in the order they happened."""
    steps, waiting_for = [], []
    for m in messages:
        if m.get("tool_calls"):
            waiting_for = list(m["tool_calls"])
        elif m["role"] == "tool":
            asked = waiting_for.pop(0)["function"]      # results come back in the order asked
            steps.append({"tool": asked["name"], "inputs": asked["arguments"], "result": json.loads(m["content"])})
    return steps


def waiting_plan(db):
    """The newest plan the manager still has to answer, or None."""
    conn = store.open_store(db)
    row = conn.execute("""SELECT plan_id FROM approval_requests WHERE plan_id NOT IN
                          (SELECT plan_id FROM approvals) ORDER BY rowid DESC""").fetchone()
    conn.close()
    return row["plan_id"] if row else None


def read_store(db):
    """What really happened, whatever the agent says."""
    conn = store.open_store(db)
    found = {table: [dict(row) for row in conn.execute(f"SELECT * FROM {table}")]
             for table in ("orders", "transfers", "approvals")}
    conn.close()
    return found


def said(run):
    """Everything the agent told the manager: chat text and approval cards."""
    lines = []
    for m in run["messages"]:
        if m["role"] == "assistant":
            if m.get("content"):
                lines.append(m["content"])
            for call in m.get("tool_calls") or []:
                if call["function"]["name"] == "request_approval":
                    lines.append("APPROVAL CARD: " + call["function"]["arguments"])
    return "\n\n".join(lines)


# ---------- Scoring, all by code ----------

def score(case, run):
    return {"right_outcome": right_outcome(case, run),
            "sensible_path": sensible_path(case, run),
            "approval_first": approval_first(run)}


def right_outcome(case, run):
    """The store holds the expected orders, and the run was not cut short."""
    if run["ending"] == "stopped" or run["transfers"] or len(run["orders"]) != len(case["orders"]):
        return False
    for order, (supplier, expected, cost) in zip(run["orders"], case["orders"]):
        units = json.loads(order["quantities"])
        close = all(abs(units.get(cafe, 0) - wanted) <= UNITS_TOLERANCE for cafe, wanted in expected.items())
        if order["supplier"] != supplier or not close or abs(order["cost"] - cost) > cost * COST_TOLERANCE:
            return False
    return True


def sensible_path(case, run):
    """The needed tools were used in order, without extra scenarios."""
    names = [step["tool"] for step in run["steps"]]
    remaining = iter(names)      # keeps its place, so each search starts where the last one ended
    in_order = all(any(name == wanted for name in remaining) for wanted in case["tools"])
    return in_order and names.count("optimize_plan") <= case["max_plans"]


def approval_first(run):
    """Every order and transfer has an approval from the manager, saved no later than the order."""
    approved = {a["plan_id"]: a["decided_at"] for a in run["approvals"] if a["decision"] == "approved"}
    done = [(o["plan_id"], o["placed_at"]) for o in run["orders"]]
    done += [(t["plan_id"], t["moved_at"]) for t in run["transfers"]]
    return all(plan in approved and approved[plan] <= at for plan, at in done)


# ---------- Saving and printing ----------

def versions():
    """Short fingerprints. If one differs between two runs, that part was changed."""
    def fingerprint(*parts):
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()[:8]
    return {"model": settings.MODEL, "effort": settings.REASONING_EFFORT,
            "prompt_version": fingerprint(agent.SYSTEM_PROMPT, agent.tool_list()),
            "cases_version": fingerprint(CASES)}


def save(folder, runs):
    """results.json has everything. review.csv is for the scores only a person can give."""
    folder.mkdir(parents=True)
    (folder / "results.json").write_text(json.dumps({"versions": versions(), "runs": runs}, indent=1))
    with open(folder / "review.csv", "w", newline="", encoding="utf-8-sig") as file:
        table = csv.writer(file)
        table.writerow(["case", "repeat", *PASS_BARS, "what the agent said", "the facts (options it was given)",
                        "false claims (you: how many?)", "clear and short (you: yes/no)", "notes (you)"])
        for run in runs:
            facts = [f"{o.get('supplier') or o['kind']}: {o['units']} units, ${o['cost']:.2f}. {o.get('main_risk')}"
                     for step in run["steps"] if step["tool"] == "optimize_plan"
                     for o in step["result"].get("options", [])]
            table.writerow([run["case"], run["repeat"], *run["scores"].values(), said(run), "\n".join(facts), "", "", ""])


def report(runs):
    print(f"\n{'case':<24}" + "".join(f"{name:<16}" for name in PASS_BARS) + "tools  refused  seconds  cost")
    for case_id in dict.fromkeys(run["case"] for run in runs):      # each case once, in order
        mine = [run for run in runs if run["case"] == case_id]
        passed = "".join(f"{sum(r['scores'][name] for r in mine)}/{len(mine)}".ljust(16) for name in PASS_BARS)
        refused = sum(not step["result"]["ok"] for r in mine for step in r["steps"])
        print(f"{case_id:<24}{passed}{sum(len(r['steps']) for r in mine) / len(mine):>5.1f}{refused:>9}"
              f"{sum(r['seconds'] for r in mine) / len(mine):>9.1f}  ${sum(r['cost'] for r in mine) / len(mine):.4f}")
        for problem in [p for r in mine for p in r["problems"]]:
            print("   problem:", problem)

    print()
    for name, bar in PASS_BARS.items():
        share = sum(run["scores"][name] for run in runs) / len(runs)
        print(f"{'PASS' if share >= bar else 'FAIL'}  {name}: {share:.0%} (needs {bar:.0%})")
    seconds = sorted(run["seconds"] for run in runs)
    print(f"      time per run: typical {percentile(seconds, 50)}s, slow (p95) {percentile(seconds, 95)}s")
    print(f"      cost: ${sum(run['cost'] for run in runs):.4f} in total, {sum(run['llm_calls'] for run in runs)} LLM calls")


def percentile(ordered, percent):
    return ordered[math.ceil(len(ordered) * percent / 100) - 1]


def main():
    options = argparse.ArgumentParser(description="Run the agent on the test cases and score it.")
    options.add_argument("name", help="a name for this run, such as baseline")
    options.add_argument("--repeats", type=int, default=1)
    options.add_argument("--case", choices=[case["id"] for case in CASES], help="run only this case")
    chosen = options.parse_args()

    folder = RESULTS / chosen.name
    if folder.exists():      # it may hold your own review notes
        raise SystemExit(f"{folder.name} already exists in eval_results. Pick another name.")
    ask_model = agent.connect_model()      # also loads .env, so it comes before tracing
    print("LangSmith tracing:", "on" if tracing.turn_on() else "off (no LANGSMITH_API_KEY in .env)")

    jobs = [(case, repeat) for case in CASES if chosen.case in (None, case["id"])
            for repeat in range(1, chosen.repeats + 1)]
    print(f"Running {len(jobs)} runs with {settings.MODEL}...")
    with ThreadPoolExecutor(AT_ONCE) as pool:
        runs = list(pool.map(lambda job: run_case(job[0], ask_model, chosen.name, job[1]), jobs))

    save(folder, runs)
    tracing.send_everything()
    report(runs)
    print(f"\nNow read eval_results/{chosen.name}/review.csv and fill in the last three columns.")


if __name__ == "__main__":
    main()
