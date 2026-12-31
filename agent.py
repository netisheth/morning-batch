"""The agent: a system prompt, a connection to the LLM, and the loop.

The LLM only ever produces text. It "calls a tool" by writing the tool's name
and inputs; this file runs the tool and sends the result back.
"""
import json
import os
from pathlib import Path

import openai
from dotenv import load_dotenv

import settings
import tracing
from tools import TOOLS, call_tool

# This explains the rules so the agent can plan well. It is not what enforces them:
# rules.py and execute_plan do. Numbers come from settings.py so the two cannot drift apart.
SYSTEM_PROMPT = f"""You help a cafe manager decide what to order for tomorrow, and correct course when \
the day goes off plan. There are three cafes (Downtown, Campus, Suburb) and five suppliers (A to E).

How to work:
1. Never calculate quantities or costs yourself. Use the tools.
2. Ask the manager a question only when the answer would change the plan.
3. Label every estimate and assumption in the approval request.
4. When the situation changes, replan from the current state. Do not repeat the old plan.
5. Never say something was done unless a tool result confirms it.
6. If something is blocked, explain why and offer the best alternative.
7. If nothing needs to change, say so and stop.
8. Make only the tool calls the decision needs. Do not explore what-ifs nobody asked about.

Rules, which the tools enforce:
- Every order and every transfer needs the manager's approval, given with a button. A chat message is not an approval.
- At most {settings.ORDERS_PER_DAY['morning']} morning and {settings.ORDERS_PER_DAY['midday']} midday order per \
delivery day. A replacement for a canceled order does not count.
- A transfer costs ${settings.TRANSFER_COST:.0f}, with at most {settings.TRANSFERS_PER_DAY} a day. \
An item cannot move back the same day.
- Do not repeat a rejected request unless its quantity changes by {settings.REJECTED_CHANGE_NEEDED:.0%} or more.
- Only a supplier can waive its own rules.

The manager is busy. Write short, plain sentences. End with what was ordered or moved, the cost, when it \
arrives, and anything they should watch."""


# ---------- Talking to the LLM ----------

def tool_list():
    """The tools as the LLM sees them: name, description and inputs. Never the code."""
    # "function" and "writes" stay out of this list, so the LLM never learns how a tool works inside
    return [{"type": "function", "function": {"name": name, "description": tool["description"],
                                              "parameters": tool["input_schema"]}}
            for name, tool in TOOLS.items()]


def connect_model():
    """Return a function that sends the conversation to the LLM and returns its reply."""
    # override: pick up a key added to .env later, without restarting a notebook
    load_dotenv(Path(__file__).parent / ".env", override=True)
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        raise SystemExit("No key found. Copy .env.example to .env and add your OpenRouter key.")
    # OpenRouter accepts the same request format as OpenAI, so the openai package works with a
    # different address. timeout is in seconds.
    client = openai.OpenAI(base_url="https://openrouter.ai/api/v1", api_key=key, timeout=120)

    def ask_model(messages):
        # The LLM remembers nothing between calls, so the whole conversation goes every time.
        try:
            response = client.chat.completions.create(
                model=settings.MODEL, messages=messages, tools=tool_list(),
                max_tokens=settings.MAX_REPLY_TOKENS,
                # extra_body carries options that OpenRouter has but the openai package does not know
                extra_body={"reasoning": {"effort": settings.REASONING_EFFORT}})
        # Every failure becomes a {"problem"}, so the loop can stop cleanly instead of crashing
        except openai.AuthenticationError:
            return {"problem": "OpenRouter rejected the key in .env"}
        except openai.APIStatusError as error:
            hint = " (out of credit)" if error.status_code == 402 else ""
            return {"problem": f"OpenRouter returned error {error.status_code}{hint}: {error.message}"}
        except openai.APIConnectionError:
            return {"problem": "Could not reach OpenRouter"}
        # model_dump() turns the response object into plain dicts and lists
        return read_reply(response.model_dump())

    return ask_model


def read_reply(response):
    """Turn a raw response into {"message", "cost", "tokens"}, or {"problem"} if it cannot be trusted."""
    # OpenRouter can report a failure inside a response that otherwise looks successful.
    if response.get("error") or not response.get("choices"):
        return {"problem": f"The model failed: {response.get('error')}"}
    choice = response["choices"][0]
    # "length" means cut off and "content_filter" means declined. Either way the reply may be
    # half finished, so none of its tool calls should run.
    if choice.get("error") or choice["finish_reason"] not in ("stop", "tool_calls"):
        return {"problem": f"The model stopped early: {choice.get('error') or choice['finish_reason']}"}

    # Keep the reasoning exactly as it came: the model needs it back to continue its train of thought.
    message = {key: choice["message"][key]
               for key in ("role", "content", "tool_calls", "reasoning_details") if choice["message"].get(key)}
    if "content" not in message and "tool_calls" not in message:
        return {"problem": "The model sent an empty reply"}
    # Some models report no cost, so fall back to 0
    usage = response.get("usage") or {}
    return {"message": message, "cost": usage.get("cost") or 0,
            "tokens": (usage.get("prompt_tokens") or 0, usage.get("completion_tokens") or 0)}


# ---------- The loop ----------

def start_conversation(task):
    # "system" sets the ground rules, "user" is the task. Later, "assistant" is the LLM and
    # "tool" is a tool result.
    return [{"role": "system", "content": SYSTEM_PROMPT}, {"role": "user", "content": task}]


def run_agent(db_path, messages, ask_model, show):
    """Let the LLM work until it finishes, needs the manager, or must be stopped.

    Adds each step to `messages`, so calling this again with the same list resumes the run.
    show(kind, details) tells the screen what happened. Returns "finished", "waiting" or "stopped".
    """
    while True:
        # 1. Ask the LLM what to do next.
        reply = ask_model(messages)
        if "problem" in reply:
            show("problem", reply["problem"])
            return "stopped"
        message = reply["message"]
        # 2. Remember what it said. This list is the only memory there is.
        messages.append(message)
        show("reply", {"text": message.get("content"), "cost": reply["cost"]})

        # No tool calls means the LLM is done. This is the normal way out.
        if not message.get("tool_calls"):
            return "finished"

        # 3. Run each tool it asked for. One reply can ask for several.
        waiting = False
        for call in message["tool_calls"]:
            # Counted from the conversation, so pausing and resuming does not reset the limit.
            if sum(m["role"] == "tool" for m in messages) >= settings.MAX_TOOL_CALLS:
                show("problem", f"Safety stop after {settings.MAX_TOOL_CALLS} tool calls")
                return "stopped"
            name, arguments, result = run_tool_call(db_path, call["function"])
            show("tool", {"name": name, "arguments": arguments, "result": result})
            # A refusal is sent back like any result, so the LLM can read the reason and recover.
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": json.dumps(result)})
            if name == "request_approval" and result.get("status") == "waiting":
                waiting = True

        # Code pauses here. We do not rely on the LLM to wait politely.
        if waiting:
            return "waiting"


def run_tool_call(db_path, function):
    """The LLM writes its inputs as JSON text, which may be broken."""
    name = function["name"]
    try:
        # A tool with no inputs may arrive as empty text, which means {}
        arguments = json.loads(function["arguments"] or "{}")
        if not isinstance(arguments, dict):
            raise ValueError("not an object")
    # Broken JSON also raises ValueError. The LLM gets this answer and can try again.
    except ValueError:
        return name, function["arguments"], {"ok": False, "code": "BAD_INPUT",
                                             "reason": "The inputs were not a valid JSON object",
                                             "next_step": "Send the call again with valid JSON"}
    # Recorded only when evals.py turned tracing on; otherwise step() does nothing.
    with tracing.step("tool", name, arguments) as finish:
        # ** turns {"plan_id": "P1"} into plan_id="P1"
        result = call_tool(db_path, name, **arguments)
        finish(result)
    return name, arguments, result


def tell_agent_manager_answered(messages, plan_id):
    """Says only that there is an answer. The agent must read it from the store with
    request_approval, so no text in the conversation can pass for an approval."""
    messages.append({"role": "user", "content":
                     f"The manager has answered the request for {plan_id}. Call request_approval for "
                     f"{plan_id} again to read the answer, then continue."})
