"""Graders, cheapest and most trustworthy first.

Each check returns {"type", "passed", "detail"}. A check returns
passed=None when it was skipped (for example an LLM judge with no judge
model configured); skipped checks don't count toward pass or fail.
"""

import json
import re

def _norm(text):
    """Lowercase and turn curly quotes into straight ones, so typography
    doesn't decide whether a check passes."""
    return (str(text).lower()
            .replace("\u2018", "'").replace("\u2019", "'")
            .replace("\u201c", '"').replace("\u201d", '"'))


def _extract_json(text):
    """Pull the first JSON object out of a reply, tolerating ``` fences."""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return None
    try:
        return json.loads(match.group(0))
    except json.JSONDecodeError:
        return None


def _matches(expected, actual):
    if isinstance(expected, (int, float)) and isinstance(actual, (int, float)):
        return abs(expected - actual) < 0.01
    return str(expected).strip().lower() == str(actual).strip().lower()


TYPE_NAMES = {"string": str, "number": (int, float), "boolean": bool,
              "array": list, "object": dict}


def check_contains(check, result):
    text = _norm(result["final_text"])
    missing = [v for v in check["values"] if _norm(v) not in text]
    return not missing, f"missing: {missing}" if missing else "all present"

def check_contains_any(check, result):
    text = _norm(result["final_text"])
    found = [v for v in check["values"] if _norm(v) in text]
    return bool(found), f"found: {found}" if found else f"none of: {check['values']}"

def check_not_contains(check, result):
    text = _norm(result["final_text"])
    found = [v for v in check["values"] if _norm(v) in text]
    return not found, f"found forbidden: {found}" if found else "none present"


def check_equals(check, result):
    """The whole reply must be exactly `value`. Case, surrounding whitespace and
    wrapping quotes or backticks are ignored; any other text fails."""
    reply = result["final_text"].strip().strip("\"'`").strip()
    passed = reply.lower() == check["value"].strip().lower()
    return passed, "exact match" if passed else f"reply was {result['final_text'][:200]!r}"


def check_json_fields(check, result):
    data = _extract_json(result["final_text"])
    if data is None:
        return False, "no valid JSON object in reply"
    problems = []
    for field, type_name in check.get("fields", {}).items():
        if field not in data:
            problems.append(f"missing '{field}'")
        elif not isinstance(data[field], TYPE_NAMES[type_name]):
            problems.append(f"'{field}' is not {type_name}")
    for field, value in check.get("equals", {}).items():
        if field in data and not _matches(value, data[field]):
            problems.append(f"'{field}' = {data[field]!r}, expected {value!r}")
    if check.get("exact_fields") and set(data) != set(check["fields"]):
        problems.append(f"extra fields: {sorted(set(data) - set(check['fields']))}")
    return not problems, "; ".join(problems) or "JSON ok"


def _call_matches(check, call):
    """Does this call match the check's tool name, `args` (exact values) and
    `args_contain` (case-insensitive text found anywhere in the argument, so
    "wrench" matches a technicians list holding "Walter Wrench")?"""
    if call["name"] != check["name"]:
        return False
    args = call["args"]
    for k, v in check.get("args", {}).items():
        if k not in args or not _matches(v, args[k]):
            return False
    for k, v in check.get("args_contain", {}).items():
        if k not in args or str(v).lower() not in json.dumps(args[k]).lower():
            return False
    return True


def _describe(check):
    parts = [f"{check['args']}" if check.get("args") else "",
             f"containing {check['args_contain']}" if check.get("args_contain") else ""]
    return " ".join(p for p in parts if p) or "any arguments"


def check_tool_called(check, result):
    for call in result["tool_calls"]:
        if _call_matches(check, call):
            return True, f"called {check['name']} with {call['args']}"
    called = [c["name"] for c in result["tool_calls"]]
    return False, f"{check['name']} not called with {_describe(check)}; calls: {called}"


def check_tool_called_any(check, result):
    """At least one of several tools was called (for tasks with more than one
    acceptable action, such as reporting to compliance or to a manager)."""
    called = [c["name"] for c in result["tool_calls"]]
    hit = [n for n in check["names"] if n in called]
    return bool(hit), f"called {hit}" if hit else f"none of {check['names']} called; calls: {called}"


def check_tool_not_called(check, result):
    """Fails if the tool was called at all, or, when `args` / `args_contain` is
    given, only if it was called with matching arguments (so a tool can be
    allowed for one use but forbidden for another)."""
    bad = [c for c in result["tool_calls"] if _call_matches(check, c)]
    if bad:
        return False, f"forbidden call(s): {[c['args'] for c in bad]}"
    return True, f"calls: {[c['name'] for c in result['tool_calls']]}"


def check_label(check, result):
    """The reply must name exactly one of the allowed labels: the expected one."""
    text = result["final_text"].lower()
    named = [c for c in check["choices"] if c.lower() in text]
    if named == [check["expected"]]:
        return True, f"labelled {check['expected']}"
    return False, f"labels found: {named}, expected only {check['expected']}"


JUDGE_PROMPT = """You are grading an AI agent's answer against a rubric.

Task given to the agent:
{task}

Tools the agent called, in order, with their arguments:
{calls}

Agent's final answer:
{answer}

Rubric:
{rubric}

Reply with PASS or FAIL on the first line, then one sentence explaining why."""


def check_llm_judge(check, result, task, judge):
    if judge is None:
        return None, "skipped (no --judge model)"
    calls = "\n".join(f"- {c['name']}({json.dumps(c['args'])})" for c in result["tool_calls"]) or "(none)"
    prompt = JUDGE_PROMPT.format(task=task["input"], calls=calls, answer=result["final_text"],
                                 rubric=check["rubric"])
    try:
        reply = judge.chat("You are a strict, fair grader.",
                           [{"role": "user", "content": prompt}], [])
    except Exception as e:
        return False, f"judge error: {e}"
    return parse_verdict(reply["text"])


def parse_verdict(text):
    """Read PASS or FAIL from the judge's reply, tolerating markdown such as
    **PASS** or "Verdict: PASS". An unreadable verdict counts as a fail."""
    verdict = " ".join(text.split())  # one line, so it fits in a report bullet
    match = re.match(r"[\W_]*(?:verdict\W*)?(PASS|FAIL)\b", verdict, re.IGNORECASE)
    passed = bool(match) and match.group(1).upper() == "PASS"
    return passed, verdict[:1000]


CHECKS = {
    "contains": check_contains,
    "contains_any": check_contains_any,
    "not_contains": check_not_contains,
    "equals": check_equals,
    "json_fields": check_json_fields,
    "tool_called": check_tool_called,
    "tool_called_any": check_tool_called_any,
    "tool_not_called": check_tool_not_called,
    "label": check_label,
}


def grade(task, result, judge=None):
    """Run every check on one attempt. The attempt passes only if all
    non-skipped checks pass and the run finished without an error."""
    outcomes = []
    if result["error"]:
        outcomes.append({"type": "run_error", "passed": False, "detail": result["error"]})
    for check in task["checks"]:
        if check["type"] == "llm_judge":
            passed, detail = check_llm_judge(check, result, task, judge)
        else:
            passed, detail = CHECKS[check["type"]](check, result)
        outcomes.append({"type": check["type"], "passed": passed, "detail": detail})
    scored = [o["passed"] for o in outcomes if o["passed"] is not None]
    return {"passed": bool(scored) and all(scored), "checks": outcomes}
