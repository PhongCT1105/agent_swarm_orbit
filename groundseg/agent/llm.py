"""Generic Claude tool-use loop shared by every agent in the organization.

Each agent (CEO or a department) is one self-hosted manual Messages-API loop:
we intercept every tool call so spending tools can be priced and gated in
code before anything reaches the game server.
"""
from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

import anthropic

log = logging.getLogger("groundseg.agent.llm")

# $SWARM_MODEL picks the model for every department and the CEO (default Claude Opus 5.5).
MODEL_PRICES = {  # USD per million tokens; cache writes are 1.25x input (5-minute TTL)
    "claude-opus-5-5": {"input": 4.00, "output": 20.00, "cache_read": 0.20, "cache_write": 5.00},
    "claude-fable-5-2": {"input": 8.00, "output": 40.00, "cache_read": 0.20, "cache_write": 10.00},
}
MODEL = os.environ.get("SWARM_MODEL", "claude-opus-5-5")
if MODEL not in MODEL_PRICES:
    raise SystemExit(f"SWARM_MODEL={MODEL!r} has no price entry; known: {', '.join(MODEL_PRICES)}")
PRICES_PER_MTOK = MODEL_PRICES[MODEL]


def _overrides() -> Dict[str, str]:
    """$SWARM_MODEL_OVERRIDES, e.g. "ceo=claude-fable-5-2,engineering=claude-fable-5-2": per-agent models,
    so routine departments can run on a cheaper model than the CEO."""
    out: Dict[str, str] = {}
    for part in (os.environ.get("SWARM_MODEL_OVERRIDES") or "").split(","):
        if "=" in part:
            k, v = (x.strip() for x in part.split("=", 1))
            if v not in MODEL_PRICES:
                raise SystemExit(f"SWARM_MODEL_OVERRIDES: {v!r} has no price entry; known: {', '.join(MODEL_PRICES)}")
            out[k] = v
    return out


MODEL_OVERRIDES = _overrides()


def model_for(agent: str, default: str = MODEL) -> str:
    """Model for one agent key (a department key, 'ceo', or a supervisor 'sup:...'/'flt:...')."""
    if agent in MODEL_OVERRIDES:
        return MODEL_OVERRIDES[agent]
    return MODEL_OVERRIDES.get(agent.split(":", 1)[0] + ":*", default)
FALLBACK_BETA = "server-side-fallback-2026-07-01"
MAX_TOOL_RESULT_CHARS = 20_000


@dataclass
class AgentTool:
    name: str
    description: str
    input_schema: dict
    handler: Callable[[dict], Any]


@dataclass
class AgentRun:
    agent: str
    text: str = ""
    stop_reason: str = ""
    turns: int = 0
    cost_usd: float = 0.0
    tool_calls: List[dict] = field(default_factory=list)
    finished: bool = False


def usage_cost(usage: Any, model: Optional[str] = None) -> float:
    def g(name: str) -> int:
        return int(getattr(usage, name, 0) or 0)
    p = MODEL_PRICES.get(model, PRICES_PER_MTOK) if model else PRICES_PER_MTOK
    return (g("input_tokens") * p["input"] + g("output_tokens") * p["output"]
            + g("cache_read_input_tokens") * p["cache_read"]
            + g("cache_creation_input_tokens") * p["cache_write"]) / 1_000_000


_TYPES = {"string": str, "number": (int, float), "integer": int, "boolean": bool, "array": list, "object": dict}


def validate_input(schema: dict, data: Any) -> List[str]:
    """Shallow JSON-Schema check (required keys, top-level types, enums, ranges)."""
    if not isinstance(data, dict):
        return ["tool input must be a JSON object"]
    errs: List[str] = []
    props = schema.get("properties", {})
    for key in schema.get("required", []):
        if key not in data:
            errs.append(f"missing required field '{key}'")
    for key, val in data.items():
        spec = props.get(key)
        if spec is None:
            if schema.get("additionalProperties") is False:
                errs.append(f"unknown field '{key}'")
            continue
        t = spec.get("type")
        py = _TYPES.get(t)
        if py is not None:
            if t in ("number", "integer") and isinstance(val, bool):
                errs.append(f"field '{key}' must be {t}")
            elif not isinstance(val, py):
                errs.append(f"field '{key}' must be {t}")
                continue
        if "enum" in spec and val not in spec["enum"]:
            errs.append(f"field '{key}' must be one of {spec['enum']}")
        if isinstance(val, (int, float)) and not isinstance(val, bool):
            if "minimum" in spec and val < spec["minimum"]:
                errs.append(f"field '{key}' must be >= {spec['minimum']}")
            if "maximum" in spec and val > spec["maximum"]:
                errs.append(f"field '{key}' must be <= {spec['maximum']}")
    return errs


def _definitions(tools: List[AgentTool]) -> List[dict]:
    defs = []
    for t in tools:
        defs.append({"name": t.name, "description": t.description, "input_schema": t.input_schema,
                     "eager_input_streaming": True})
    if defs:
        defs[-1]["cache_control"] = {"type": "ephemeral"}
    return defs


def _render(result: Any) -> str:
    s = result if isinstance(result, str) else json.dumps(result, default=str)
    if len(s) > MAX_TOOL_RESULT_CHARS:
        s = s[:MAX_TOOL_RESULT_CHARS] + "...[truncated]"
    return s


TURN_WARNING = ("[harness] You have {n} turn(s) left in this cycle. Do not start new research: submit "
                "your proposal or memo now if you have one, then call finish with your report.")


def _with_cache(messages: List[dict]) -> List[dict]:
    """Copy of `messages` whose last block carries a cache breakpoint, so each turn re-reads the
    growing conversation from cache instead of paying full input price. Never mutates the input."""
    if not messages:
        return messages
    last = dict(messages[-1])
    content = last["content"]
    if isinstance(content, str):
        content = [{"type": "text", "text": content}]
    content = list(content)
    if content and isinstance(content[-1], dict):
        content[-1] = dict(content[-1], cache_control={"type": "ephemeral"})
    last["content"] = content
    return messages[:-1] + [last]


def run_agent(client: Any, *, agent: str, system: str, user: str, tools: List[AgentTool],
              model: str = MODEL, effort: str = "medium", max_turns: int = 12,
              finish_tool: str = "finish", on_cost: Optional[Callable[[float, Any], None]] = None,
              max_tokens: int = 64000) -> AgentRun:
    """Run one agent to completion: loop until it calls `finish_tool`, ends its turn,
    refuses, or hits `max_turns`. Never raises on API errors."""
    run = AgentRun(agent=agent)
    by_name: Dict[str, AgentTool] = {t.name: t for t in tools}
    defs = _definitions(tools)
    messages: List[dict] = [{"role": "user", "content": user}]
    sys_blocks = [{"type": "text", "text": system, "cache_control": {"type": "ephemeral"}}]

    for turn in range(max_turns):
        run.turns = turn + 1
        try:
            with client.beta.messages.stream(
                model=model, max_tokens=max_tokens, system=sys_blocks, tools=defs, messages=_with_cache(messages),
                thinking={"type": "adaptive"}, output_config={"effort": effort},
                betas=[FALLBACK_BETA], fallbacks="default",
            ) as stream:
                resp = stream.get_final_message()
        except anthropic.RateLimitError as e:
            run.stop_reason = "api_error:RateLimitError"; log.error("%s rate limited: %s", agent, e); break
        except anthropic.APIStatusError as e:
            run.stop_reason = f"api_error:{type(e).__name__}"; log.error("%s API status error: %s", agent, e); break
        except anthropic.APIConnectionError as e:
            run.stop_reason = f"api_error:{type(e).__name__}"; log.error("%s connection error: %s", agent, e); break
        except json.JSONDecodeError as e:
            run.stop_reason = "invalid_json"; log.error("%s produced invalid tool JSON: %s", agent, e); break

        cost = usage_cost(getattr(resp, "usage", None), model)
        run.cost_usd += cost
        if on_cost:
            on_cost(cost, getattr(resp, "usage", None))

        content = list(getattr(resp, "content", []) or [])
        messages.append({"role": "assistant", "content": content})
        texts = [getattr(b, "text", "") for b in content if getattr(b, "type", "") == "text"]
        if texts:
            run.text = "\n".join(t for t in texts if t)
        stop = getattr(resp, "stop_reason", "")
        if stop in ("refusal", "max_tokens"):
            run.stop_reason = stop
            break
        uses = [b for b in content if getattr(b, "type", "") == "tool_use"]
        if not uses:
            run.stop_reason = stop or "end_turn"
            break

        results = []
        finished = False
        for b in uses:
            tool = by_name.get(b.name)
            inp = getattr(b, "input", None)
            is_error = False
            if tool is None:
                out, is_error = f"unknown tool '{b.name}'", True
            else:
                errs = validate_input(tool.input_schema, inp)
                if errs:
                    out, is_error = "invalid input: " + "; ".join(errs), True
                else:
                    try:
                        out = tool.handler(inp)
                        if isinstance(out, dict) and out.get("_error"):
                            is_error = True
                            out = {k: v for k, v in out.items() if k != "_error"}
                    except Exception as e:  # a tool bug must not kill the cycle
                        log.exception("%s tool %s failed", agent, b.name)
                        out, is_error = f"tool error: {type(e).__name__}: {e}", True
            run.tool_calls.append({"name": b.name, "input": inp, "is_error": is_error})
            results.append({"type": "tool_result", "tool_use_id": b.id, "content": _render(out), "is_error": is_error})
            if b.name == finish_tool and not is_error:
                finished = True
                if isinstance(inp, dict) and inp.get("report"):
                    run.text = str(inp["report"])
        left = max_turns - (turn + 1)
        if not finished and 0 < left <= 2:
            results.append({"type": "text", "text": TURN_WARNING.format(n=left)})
        messages.append({"role": "user", "content": results})
        if finished:
            run.stop_reason, run.finished = "finish", True
            break
    else:
        run.stop_reason = "max_turns"
        if not run.text:
            names = [c["name"] for c in run.tool_calls[-8:]]
            run.text = f"(ran out of turns without a report; last tool calls: {names})"
    return run
