"""Optional LangSmith tracing. Only evals.py turns it on, and only if .env has a key.

We record steps by hand instead of using LangSmith's evaluate(), because that also uploads
your git name, email and repo address. Here, only what is passed to step() is sent, plus
basic facts LangSmith adds, such as the Python version and commit id.
"""
import os
from contextlib import contextmanager

langsmith = None      # stays None while tracing is off


def turn_on(project="morning-batch"):
    """Returns True if traces will be sent."""
    global langsmith
    if not os.environ.get("LANGSMITH_API_KEY"):
        return False
    import langsmith as library      # imported here, so nothing else needs it installed
    os.environ.setdefault("LANGSMITH_PROJECT", project)
    os.environ["LANGSMITH_TRACING"] = "true"
    langsmith = library
    return True


@contextmanager
def step(kind, name, inputs, **metadata):
    """Record one step: a case ("chain"), an LLM call ("llm") or a tool call ("tool").

    Steps started inside another step appear under it, which gives one tree per case.
    Use it as:  with step(...) as finish:  ...  finish(outputs)
    """
    if langsmith is None:
        yield lambda outputs, usage=None, **more: None
        return
    with langsmith.trace(name, kind, inputs=inputs, metadata=metadata) as run:
        def finish(outputs, usage=None, **more):
            run.set(outputs=outputs, metadata=more)
            if usage:
                run.set(usage_metadata=usage)
        yield finish


def send_everything():
    """Traces are sent in the background, so wait for them before the program ends."""
    if langsmith is not None:
        from langsmith.run_trees import get_cached_client
        get_cached_client().flush()
