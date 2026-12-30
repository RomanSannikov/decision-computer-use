# Decision Computer Use

Local macOS CLI with **one approval per action by default**. Interactive
mode loads and warms up the selected model before showing the first goal
prompt, then reuses it. After app selection, all executable actions come
from the live macOS accessibility tree. Paths in a goal are ordinary text,
not instructions to open anything directly.

```sh
./dcu --apps                         # read-only list, no inference
./dcu                                # enter goals interactively
./dcu --model opendecider --debug
./dcu --model decima "Click Today in Calendar"
./dcu --debug --confidence 20        # trace each decision
./dcu --confidence 30 "Open GitHub in Safari"
./dcu --confidence 30 -- Open GitHub in Safari
./dcu --confidence 30 -p "Open GitHub in Safari"
./dcu --yolo                         # automatic for this session
./dcu --yolo --max-clicks 1 --confidence 70 "Click Today in Calendar"
```

Pass a quoted goal directly, without `-p` or `--`. Use `--` after the flags
if the goal contains words that look like options. Everything after `--`
is joined into one goal. `-p` / `--prompt` also works. The CLI runs the goal
once and exits. This does not skip approval prompts.

`--model` selects one local checkpoint for the whole run:

| Flag | Checkpoint | Runtime |
| --- | --- | --- |
| `--model gliclass` (default) | GLiClass v4 Edge | PyTorch, single-label softmax |
| `--model opendecider` | OpenDecider Nano | PyTorch |
| `--model decima` | Decima Base | ONNX int8, CPU |

The same UI choices, stop reasons and approvals apply to every model.
`--confidence 70` or `--confidence 70%` requires a winning probability of
at least 70% for app selection, each executable action, and a positive
verification verdict. The range is
0-100 (default 50). Use either this flag or the equivalent `--min-confidence 0.7`,
not both. Models differ in calibration, so identical scores need not imply
identical accuracy.

`--debug` prints the state, question, model timing, and regional, shortlist
and verification scores to stderr, including discarded options and retained
IDs. The usual app and final scores stay on stdout. `>` marks the highest
score in each vote. Traces can contain private titles, paths, names, and goals.
Debugging does not change decisions or permissions: `--yolo` still acts.

Allow your terminal in **System Settings > Privacy & Security > Device Control
and Data Access** (Accessibility on older macOS versions). Open the target
app yourself. Activation may move focus; switch back to the terminal to
review the next proposal in approval mode.

`y` or `yes` approves only the displayed action. `n` or Enter declines and
ends that goal. `q` or Ctrl+C exits. Piped input cannot approve actions.
Clicks are real: check the app and label before approving. Approval replies
at the goal prompt are ignored.

**`--yolo` activates apps and executes actions without asking**, including
potentially irreversible actions. It applies only to this invocation. The
harness waits up to two seconds for initial activation, then checks focus
again before each automatic action. It never reactivates an app after focus
loss. A focus or target change stops the goal, not the interactive session.

## How decisions work

1. **Observe.** Read up to 500 accessibility nodes from the active window,
   menu bar, and open menus. Keep the parent-child relationships, selection
   and expansion states, and available native actions.
2. **Group.** Collapse layout wrappers into named regions such as a toolbar,
   sidebar, column browser, or web content. An open menu or dialog becomes
   the active scope; the opener and background controls are excluded.
3. **Choose.** Use concise titles rather than repeated action verbs and
   default states. The current app's own menu is labeled `Application menu`.
   Each region nominates one target or abstains. The final vote compares
   nominees with their region paths and the counts of regions and abstentions.
   A single region goes straight to the final decision.
4. **Act and verify.** Recheck the chosen native control, perform the action,
   then observe again. A separate decision compares the request with new
   evidence, such as a selected item, changed setting, window, menu, dialog,
   or document location. Web locations omit credentials, queries and fragments.
   Available commands, prior clicks and a generic change flag are not evidence.

Selected tabs and radio buttons are not click candidates. Selection changes
can inform verification, not the next action vote. Click history stays local
to the loop guard; neither decision receives a list of past actions.
The goal is input to the model, not a filter on the tree. The harness does not
hide or reorder controls based on words in the goal.

Repeated labels include a link destination (host and path) or parent label
when available. If still identical, they get occurrence numbers. In both
modes the model's choice is bound to the original native element, never a row
number. A missing or changed target cancels the press. An occurrence number
distinguishes controls but doesn't reveal which destination you intended.

## Stopping

Application and action votes offer `no_match` and `unclear_goal` as
independent alternatives. A regional stop drops only that region. If all
regions abstain or the final vote stops, no further action is taken. This
does not imply success. Stop probabilities are never added together.

Only the verifier can report `verified`. A `pending` verdict or no new
observable evidence leaves the goal unverified. The harness can then
consider another action within the existing loop and action limits. A
verification tie, truncation or below-threshold positive verdict stops the
goal without claiming success. Verification is a model judgment, not a
guarantee.

Above 64 choices within a region, the model scores candidates in parallel groups of up to
32. Up to two options per group that beat both stop scores advance to a
fresh comparison. Empty shortlists are skipped, not voted on again.
`--confidence` applies to the final decision, not the group scores. The printed
IDs still refer to the original controls.

`>` marks the model's highest probability, not an executed action. Control
labels include selection, check and expansion states when macOS exposes them.
Revisiting a screen is allowed. If the model proposes a control already pressed
in the same observed state during this goal, the harness stops before
pressing it again. Changing the order of controls alone does not count as
a state change.

The harness also stops on a low score (default 50%), tie, or truncated model
input. `--max-clicks` limits physical actions after activation (default 8).
Some apps expose few or no actionable controls.

## Fresh setup

```sh
python3.11 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
```

Cache only the models you plan to use. These downloads are separate from
`./dcu`, which runs offline and never switches models on a cache miss.

```sh
.venv/bin/hf download manjunathshiva/opendecider-nano
.venv/bin/hf download knowledgator/gliclass-v4-edge config.json model.safetensors tokenizer.json tokenizer_config.json
.venv/bin/hf download amyrmahdy/decima-base --include 'onnx/int8/*'
```
