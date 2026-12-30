"""Choose a running app and its next controls. Ask before each action by default."""

import argparse
import json
import logging
import sys
import time
from collections import Counter
from math import ceil

from opendecider import Choice

import macos
from local_models import DEFAULT_MODEL, MODELS, DecisionError, local_model
from ui_tree import action_tree, outcome


TRACE = logging.getLogger("dcu.trace")
QUIT = {"q", "quit", "exit", "stop"}
STOP_OPTIONS = {
    "no_match": "The goal is clear, but none of these options helps.",
    "unclear_goal": "The request is ambiguous or missing essential details.",
}
VERIFY_OPTIONS = {
    "verified": "Yes, the requested end state is directly visible.",
    "pending": "No, the result is missing, incomplete or uncertain.",
}
ACTION_QUESTION = "Which visible target directly advances this request?"
SINGLE_PASS_LIMIT = 64
GROUP_SIZE = 32
REGION_BATCH_SIZE = 8


def percentage(value):
    percent = float(value.removesuffix("%"))
    if not 0 <= percent <= 100:
        raise argparse.ArgumentTypeError("must be between 0 and 100")
    return percent / 100


def score_table(vote, answer, *, precision=1):
    width = max(map(len, vote.criteria))
    rows = []
    for key, description in vote.criteria.items():
        marker = ">" if key == answer["choice"] else " "
        score = answer["probabilities"][key]
        rows.append(f" {marker} {key:>{width}}  {score:6.{precision}%}  {description}")
    return "\n".join(rows)


def decide(model, state, questions, stage, names=None):
    result = model.system_one(state, questions)
    if TRACE.isEnabledFor(logging.DEBUG):
        TRACE.debug(
            "%s | %.1f ms | state: %s",
            stage, result["latency_ms"], json.dumps(state, ensure_ascii=False),
        )
        for key, vote in questions.items():
            answer = result["answers"][key]
            title = names[key] if names else key
            status = " (truncated)" if answer.get("truncated") else ""
            # Application and final scores are already printed by choose().
            details = "" if key == "action" else "\n" + score_table(vote, answer, precision=3)
            TRACE.debug("%s%s | %s%s", title, status, vote.instructions, details)
    return result


def shortlist(model, state, question, options, stage):
    items = list(options.items())
    count = ceil(len(items) / GROUP_SIZE)
    groups = {f"group{i}": dict(items[i::count]) for i in range(count)}
    questions = {key: Choice(question, group | STOP_OPTIONS) for key, group in groups.items()}
    result = decide(model, state, questions, f"{stage} | shortlist ({len(items)} choices)")

    # Probabilities are relative to each group. Compare the finalists in a fresh decision.
    finalists = {}
    stops = Counter()
    for key, group in groups.items():
        answer = result["answers"][key]
        if answer.get("truncated"):
            print("EXIT: model input was truncated during shortlisting.")
            return None
        scores = answer["probabilities"]
        stop = max(STOP_OPTIONS, key=scores.get)
        stops[stop] += 1
        for candidate in sorted(group, key=scores.get, reverse=True)[:2]:
            if scores[candidate] > scores[stop]:
                finalists[candidate] = group[candidate]

    print(f"Shortlist: {len(items)} choices in {count} groups -> "
          f"{len(finalists)} retained ({result['latency_ms']:.1f} ms)")
    if not finalists:
        reasons = ", ".join(f"{reason}: {count}" for reason, count in stops.items())
        print(f"All groups stopped ({reasons}).")
    else:
        TRACE.debug("%s | retained IDs: %s", stage, ", ".join(finalists))
    return finalists


def ballot(model, state, question, candidates, stage):
    targets = {f"c{i}": item for i, item in enumerate(candidates, 1)}
    options = {key: label for key, (label, _) in targets.items()}
    while len(options) > SINGLE_PASS_LIMIT:
        options = shortlist(model, state, question, options, stage)
        if options is None:
            return None, None
    if not options:
        return {}, None
    return targets, Choice(question, options | STOP_OPTIONS)


def choose(model, state, question, candidates, minimum, *, stage="Final action"):
    print(f"\n{question}")
    if not candidates:
        print("EXIT: no available actions.")
        return None
    targets, vote = ballot(model, state, question, candidates, stage)
    if vote is None:
        return None
    options = vote.criteria
    result = decide(model, state, {"action": vote}, stage)
    answer = result["answers"]["action"]
    winner = answer["choice"]
    scores = answer["probabilities"]
    print(score_table(vote, answer))
    print(f"Model: {result['latency_ms']:.1f} ms")

    if answer.get("truncated"):
        print("EXIT: model input was truncated.")
    elif winner in STOP_OPTIONS:
        print(f"EXIT: {winner} - {STOP_OPTIONS[winner]}")
    elif winner not in options:
        print("EXIT: no action proposed.")
    elif not minimum <= scores[winner] <= 1:
        print(f"EXIT: confidence below {minimum * 100:g}%.")
    elif list(scores.values()).count(scores[winner]) > 1:
        print("EXIT: tied choices.")
    else:
        return targets[winner]
    return None


def approve(action, *, yolo=False):
    if yolo:
        print(f"[YOLO] {action}", flush=True)
        return True
    if not (sys.stdin.isatty() and sys.stdout.isatty()):
        print("EXIT: approval requires an interactive terminal.")
        return False
    reply = input(f"Approve: {action}? [y/N/q] ").strip().lower()
    if reply in QUIT:
        sys.exit(0)
    if reply not in {"y", "yes"}:
        print("Declined. Stopping this goal.")
        return False
    return True


def next_screen(app):
    # Allow a temporarily empty window to populate, even if the controls are unchanged.
    deadline = time.monotonic() + 1.5
    while True:
        macos.wait_for_ui(0.15)
        screen = macos.observe(app)
        if screen.controls or time.monotonic() >= deadline:
            return screen


def control_choices(controls, app_name):
    available = [(c.caption(app_name), c) for c in controls if not c.current_tab]
    counts = Counter((c.path, title) for title, c in available)
    occurrences = Counter()
    choices = []
    for label, control in available:
        key = (control.path, label)
        if counts[key] > 1:
            occurrences[key] += 1
            label += f" [{occurrences[key]}/{counts[key]}]"
        choices.append((label, control))
    return choices


def nominees(model, state, scope, groups):
    """Evaluate independent regions on one snapshot. No UI operations happen here."""
    question = "Which person, place or item in this list is named in the request?"
    finalists = []
    for start in range(0, len(groups), REGION_BATCH_SIZE):
        questions = {}
        regions = {}
        for i, (path, actions) in enumerate(groups[start:start + REGION_BATCH_SIZE], start):
            name = " > ".join(path) or scope
            targets, vote = ballot(model, state, question, actions, name)
            if targets is None:
                return None
            if vote is None:
                print(f"  {name} -> no candidates survived shortlisting")
                continue
            key = f"region{i}"
            questions[key] = vote
            regions[key] = (name, targets)

        if not questions:
            continue
        names = {key: name for key, (name, _) in regions.items()}
        results = decide(model, state, questions, f"Regions in {scope}", names)["answers"]
        for key, (name, targets) in regions.items():
            answer = results[key]
            if answer.get("truncated"):
                print(f"EXIT: model input was truncated in {name}.")
                return None
            winner = answer["choice"]
            scores = answer["probabilities"]
            if winner not in questions[key].criteria:
                print(f"EXIT: unknown choice in {name}.")
                return None
            if winner in STOP_OPTIONS:
                print(f"  {name} -> {winner} ({scores[winner]:.1%})")
            elif list(scores.values()).count(scores[winner]) > 1:
                print(f"  {name} -> tied choices")
            else:
                label, control = targets[winner]
                print(f"  {name} -> {label} ({scores[winner]:.1%})")
                finalists.append((f"{name} > {label}", control))
    return finalists


def choose_action(model, goal, scope, branch, minimum):
    groups = list(branch.groups())
    if len(groups) <= 1:
        path, actions = groups[0] if groups else ((), [])
        print(f"\nScope: {' > '.join((scope, *path))}")
        selected = choose(model, goal, ACTION_QUESTION, actions, minimum)
        if selected is None:
            return None
        label, control = selected
        return " > ".join((*path, label)), control

    print(f"\nScope: {scope} | Comparing {len(groups)} regions")
    finalists = nominees(model, goal, scope, groups)
    if finalists is None:
        return None
    if not finalists:
        print("EXIT: no region proposed an action.")
        return None
    context = {"goal": goal, "regions": len(groups), "abstentions": len(groups) - len(finalists)}
    return choose(model, context, ACTION_QUESTION, finalists, minimum)


def verify_goal(model, goal, evidence, minimum):
    if not evidence:
        print("Verification: no new observable result.")
        return False
    question = f"Does the visible evidence show the requested result? Request: {goal}"
    result = decide(model, evidence, {"outcome": Choice(question, VERIFY_OPTIONS)}, "Verification")
    answer = result["answers"]["outcome"]
    if answer.get("truncated"):
        raise DecisionError("Verification input was truncated. Result unverified.")
    scores = answer["probabilities"]
    winner = answer["choice"]
    if winner not in VERIFY_OPTIONS or scores["verified"] == scores["pending"]:
        raise DecisionError("Inconclusive verification. Stopping without claiming success.")
    if winner == "verified" and not minimum <= scores[winner] <= 1:
        raise DecisionError("Verification below the confidence threshold. Result unverified.")
    print(f"Verification: {winner} ({scores[winner]:.1%}, {result['latency_ms']:.1f} ms)")
    return winner == "verified"


def run_goal(model, goal, minimum, max_clicks, *, yolo=False):
    selected = choose(model, goal, "Which running app is needed for this request?",
                      macos.apps(), minimum, stage="Application")
    if selected is None:
        return
    name, app = selected
    target = f"{name} (PID {app.processIdentifier()})"
    if not approve(f"activate {target}", yolo=yolo):
        return
    macos.activate(name, app, require_frontmost=yolo)
    if not yolo:
        print("Activation requested. Return to this terminal for each approval.", flush=True)

    executed = set()
    before = None
    while True:
        view = next_screen(app)
        facts = view.evidence(name)
        if before is not None and verify_goal(model, goal, outcome(before, facts), minimum):
            return
        if len(executed) >= max_clicks:
            print(f"EXIT: reached the limit of {max_clicks} actions. Result unverified.")
            return

        choices = control_choices(view.controls, name)
        selected = choose_action(model, goal, view.scope, action_tree(choices), minimum)
        if selected is None:
            return
        location, action = selected
        screen = (view.scope, view.selection, view.locations,
                  tuple(sorted((c.path, c.action, c.label) for _, c in choices)))
        step = (screen, location, action.action)
        if step in executed:
            print(f"EXIT: already used {location!r} in this control state. Not repeating it.")
            return
        if not approve(f"{action.verb} {location!r} in {target}", yolo=yolo):
            return
        macos.perform(app, action, view.scope, require_frontmost=yolo)
        executed.add(step)
        before = facts
        print(f"Sent: {action.verb} {location!r}. Refreshing controls...")


def main():
    parser = argparse.ArgumentParser(
        prog="dcu", description=__doc__, allow_abbrev=False,
        epilog='Example: dcu --confidence 30 "Open GitHub in Safari"',
    )
    parser.add_argument("goal", nargs="*", help="one request, optionally after --; omit for interactive mode")
    parser.add_argument("-p", "--prompt", metavar="TEXT", help="one request instead of a positional goal")
    parser.add_argument("--apps", action="store_true", help="list apps without loading the model")
    parser.add_argument(
        "--model", choices=MODELS, default=DEFAULT_MODEL,
        help="local decision model (default: %(default)s)",
    )
    parser.add_argument("--debug", action="store_true", help="trace model inputs and regional scores to stderr")
    parser.add_argument(
        "--yolo", action="store_true",
        help="activate apps and execute actions without per-action approval for this run",
    )
    confidence = parser.add_mutually_exclusive_group()
    confidence.add_argument(
        "--confidence", type=percentage, metavar="PERCENT", dest="min_confidence",
        help="stop below this confidence percentage (0-100, default 50%%)",
    )
    confidence.add_argument(
        "--min-confidence", type=float, metavar="PROBABILITY",
        help="same threshold as a probability (0-1)",
    )
    parser.set_defaults(min_confidence=0.5)
    parser.add_argument("--max-clicks", type=int, default=8, help="action limit after activation (default 8)")
    args = parser.parse_args()
    if args.debug:
        logging.basicConfig(format="[debug] %(message)s")
    TRACE.setLevel(logging.DEBUG if args.debug else logging.WARNING)
    if not 0 <= args.min_confidence <= 1:
        parser.error("--min-confidence must be between 0 and 1")

    if args.max_clicks < 1:
        parser.error("--max-clicks must be positive")

    if args.apps:
        for name, _ in macos.apps():
            print(name)
        return

    if args.prompt is not None and args.goal:
        parser.error("use either --prompt or a positional goal, not both")
    request = (args.prompt if args.prompt is not None else " ".join(args.goal)).strip()
    if (args.prompt is not None or args.goal) and not request:
        parser.error("goal cannot be empty")
    if request.lower() in QUIT:
        return

    mode = "YOLO: no action approvals" if args.yolo else "y approves ONE action"
    print(f"LIVE macOS | {mode} | min confidence {args.min_confidence * 100:g}% | Ctrl+C to exit")
    print(f"Loading {MODELS[args.model].title} (local)...", flush=True)
    TRACE.debug("Model: %s", MODELS[args.model].repo)
    start = time.monotonic()
    model = local_model(args.model)
    if not request:
        # Initialize the inference backend before the first interactive goal.
        model.system_one("ready", {"warmup": Choice("Which state?", {"ready": "Ready"} | STOP_OPTIONS)})
    print(f"Ready in {time.monotonic() - start:.1f}s.", flush=True)

    prompt = "\n[YOLO] Goal (q to quit): " if args.yolo else "\nGoal (q to quit): "
    while True:
        goal = request or input(prompt).strip()
        if goal.lower() in QUIT:
            return
        if not goal:
            continue
        if not request and goal.lower() in {"y", "yes", "n", "no"}:
            print("No action is awaiting approval. Enter a new goal or q to quit.")
            continue
        try:
            run_goal(model, goal, args.min_confidence, args.max_clicks, yolo=args.yolo)
        except (macos.ActionStopped, DecisionError) as error:
            if request:
                raise
            print(f"EXIT: {error}")
        if request:
            return


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        print("\nExited.")
    except RuntimeError as error:
        sys.exit(f"EXIT: {error}")
