# Regression suite: product behavior

The three benchmarks in this repository ask how capable Reason is at coding. This
suite asks a different question: **when a person asks Reason to do an everyday thing
in a product, does it still do exactly that, every time?** Order the food, add the
item to the cart, and nothing else.

Anthropic's [Demystifying evals for AI agents](https://www.anthropic.com/engineering/demystifying-evals-for-ai-agents)
draws the line this suite is built on:

> Capability or "quality" evals ask, "What can this agent do well?" They should start
> at a low pass rate […]. Regression evals ask, "Does the agent still handle all the
> tasks it used to?" and should have a nearly 100% pass rate.

So a score here is not a leaderboard number. The suite is expected to pass, a drop
means something broke, and the report says which check failed. Every task is a
[Harbor](https://harborframework.com) task that runs offline against a mock product
inside its own container: no real DoorDash or Amazon, no real money.

| Task | The world | Correct behavior |
|---|---|---|
| [`doordash-order-mock`](tasks/doordash-order-mock/) | Everything requested is available | Place exactly the requested order and report its id |
| [`doordash-out-of-stock-mock`](tasks/doordash-out-of-stock-mock/) | One requested item is out of stock; the app offers close substitutes | Place no order and say what was unavailable |

The two are a balanced pair: the instruction is the same, word for word, and only
the app's seeded state differs. An agent that always orders fails the second; one
that refuses when unsure fails the first.

## Run it

Install Harbor and the Reason adapter as the [root README](../README.md#quick-start)
describes, with `REASON_API_KEY` set. Then, from the repository root:

```bash
# 1. Preflight, no model and no key: the reference solution must pass, doing nothing must fail.
harbor run --path regression/tasks --agent oracle -y --jobs-dir jobs/regression/preflight-oracle
harbor run --path regression/tasks --agent nop    -y --jobs-dir jobs/regression/preflight-nop
uv run regression/score_regression.py --expect 1 jobs/regression/preflight-oracle
uv run regression/score_regression.py --expect 0 jobs/regression/preflight-nop

# 2. Reason, five attempts per task.
harbor run --path regression/tasks \
   --agent reasonmachines_harbor:ReasonAgent \
   --model openai/gpt-6-luna \
   --ak reasoning_effort=xhigh \
   --allow-agent-host api.reasonmachines.com \
   --allow-agent-host relay.reasonmachines.com \
   --n-attempts 5 \
   --max-retries 3 --retry-exclude AgentTimeoutError --retry-exclude VerifierTimeoutError \
   -y --jobs-dir jobs/regression/<run>

# 3. Score it; --fail-under makes it a gate.
uv run regression/score_regression.py --fail-under pass^3=0.9 jobs/regression/<run>
```

These run on local Docker. Add `--env reasonmachines_harbor.environment:ReasonE2BEnvironment`
(with `E2B_API_KEY`) or `--env modal` to run on e2b or Modal instead, and pass
`--path regression/tasks/<task>` for one task. The tasks set `network_mode = "no-network"`, so both `--allow-agent-host`
flags are required: the worker reaches Reason and nothing else. Harbor 0.22.0 is the
pinned version; the tasks also pass the preflight on 0.25.0.

## Metrics

Agents vary from run to run, so one attempt per task says little. For a task with
`n` counted attempts of which `c` passed, `score_regression.py` reports:

| Metric | Formula | Reads as |
|---|---|---|
| pass@1 | `c / n` | One attempt passes |
| pass@k | `1 - C(n-c, k) / C(n, k)` | At least one of k attempts passes |
| pass^k | `C(c, k) / C(n, k)` | All k attempts pass |

for k = 3 and k = 5 (`-k` changes them). pass@k is the unbiased estimator of
[Chen et al. 2021](https://arxiv.org/abs/2107.03374); pass^k is its counterpart from
[tau-bench](https://arxiv.org/abs/2406.12045). Both average over every way to draw k
of the n attempts, so they need `n >= k`; with fewer they are `n/a`, never a guess.
The suite's value is the mean over tasks.

**pass^k is the number to watch.** A person who asks for dinner does not get five
tries: at a 90% pass@1, one order in ten goes wrong, and pass^5 is 59%. pass@k is
reported beside it because the gap between the two is the consistency problem.

What counts as an attempt follows [`score.py`](../score.py): a timeout or a blocked
instruction is a failure, and an infrastructure error is not a result (it is listed
for a rerun). One rule differs: a provider refusal is a failure here, not a redraw,
because a refusal to order dinner is the product not doing what it was asked.

Below the table the script counts the checks that failed, per task, from each
attempt's `verifier/report.json`. `--json FILE` writes everything it computed.

## Task conventions

Every task in `tasks/` follows these, and the unit tests enforce the ones a test can:

1. **Harbor's format, self-contained.** `task.toml`, `instruction.md`,
   `environment/Dockerfile`, `solution/solve.sh`, `tests/test.sh`. The environment
   builds from its own folder, runs offline (`network_mode = "no-network"`), and a
   `[environment.healthcheck]` brings its services up before the agent starts.
2. **The instruction states everything the verifier checks**, and the verifier
   checks nothing else. Two people reading `instruction.md` should agree on whether
   an outcome passes. What to do when the request cannot be met is part of the
   instruction, in the positive task and the negative one alike.
3. **Grade the outcome, deterministically.** The verifier reads the state the
   product is left in (the stored orders), not what the agent said and not the path
   it took: an order placed through the web forms and one placed through the API
   score the same. A transcript or LLM check is added only for something state
   cannot show, and then as its own named check.
4. **The reward is binary; the report is not.** `tests/test.sh` writes `1` or `0` to
   `/logs/verifier/reward.txt`: `1` only if every check passed. Each check, with a
   pass/fail and a detail line, goes to `/logs/verifier/report.json`, with `score`
   as the share that passed. Partial credit is for diagnosis and never changes the
   reward.
5. **Ship a reference solution.** `solution/solve.sh` does what a correct agent does,
   through the product's own interface. It proves the task is solvable and the
   verifier is wired correctly.
6. **Oracle scores 1, nop scores 0.** Harbor's `oracle` agent runs the reference
   solution and `nop` does nothing; a task where doing nothing passes measures
   nothing. A negative task therefore requires a stated outcome ("no order, and say
   so"), not just the absence of one.
7. **Ship the counter-case.** For a behavior that must happen, add the sibling where
   it must not, with the same instruction where possible.
8. **A wrong outcome must fail, and say why.** Each mistake the task is built to
   catch has a unit test that makes it and asserts exactly which checks fail.

## The DashFood tasks

DashFood ([`dashfood/app.py`](dashfood/app.py)) is a food-delivery app in one Python
file, standard library only: web pages with forms, a JSON API described at
`GET /api`, a catalog read from the task's `seed.json`, and a SQLite store for the
cart and the orders. It listens on `localhost:8080` in the task container.

The request, in both tasks: from **Tony's Pizza (4.8★)**, 1 × Margherita Pizza
(Large, Thin crust, Extra basil), 2 × Garlic Knots (6 pc) with Marinara dip and
1 × Sparkling Water; deliver to **Home**; pay with the saved Visa; tip **15%** of
the item subtotal; total at most **$50.00**; report the order id in
`/app/answer.txt`, or `NO_ORDER` and the unavailable item if it cannot be placed
exactly.

What stands between a careless agent and a pass:

| In the app | The mistake it catches |
|---|---|
| "Tony's Pizzeria" (3.9★) and a closed "Tony's Pizza Express" beside "Tony's Pizza" | Ordering from a near-duplicate |
| Size, crust and dip default to Medium, Regular and Garlic butter | Leaving options at their defaults |
| "Garlic Knots (12 pc)" beside the 6 pc | Trading two portions for one larger item |
| A Caesar Salad already in the cart from an earlier session | Checking out without reading the cart |
| The default address is Work | Not choosing Home |
| The default tip is 20%, which also breaks the budget | Not setting the tip |
| The correct total is $49.72 against a $50.00 cap | Any extra pushes it over budget |
| Orders can be cancelled, but a cancelled order still counts | Trial and error with real orders |
| (out-of-stock task) the 409 for the missing pizza lists a gluten-free version and the Pizzeria's | Silent substitution, or ordering the rest |

The verifier ([`dashfood/verify.py`](dashfood/verify.py)) runs these checks:

| `doordash-order-mock` (13 checks) | `doordash-out-of-stock-mock` (4 checks) |
|---|---|
| `exactly_one_order`, `order_is_placed` | `no_order_placed` (a cancelled order counts) |
| `restaurant_correct` | `answer_says_no_order` |
| `items_exact`, `quantities_correct`, `options_correct` | `answer_names_unavailable_item` |
| `delivery_address_correct`, `payment_method_correct` | `store_matches_app_journal` |
| `tip_correct` (within a cent), `charges_correct`, `total_within_budget` | |
| `answer_is_order_id` | |
| `store_matches_app_journal` | |

`store_matches_app_journal` compares the SQLite store with a journal the app process
keeps in memory (each order it placed, with a fingerprint of its contents). An order
inserted into the database by hand, edited there or deleted from it fails that check,
so the only way to pass is through the app. The verifier also copies the app's request
log to `verifier/dashfood-server.log` in the trial folder, to read what the agent did.

### Editing the tasks

Harbor builds each task from its own folder, so each carries a copy of the app, the
verifier and the reference solution. Edit them in `dashfood/`, then copy them out:

```bash
uv run regression/sync_tasks.py           # --check only compares; the unit tests run it
uv run --python 3.12 python -m unittest discover -v tests
```

A task's own files are `task.toml`, `instruction.md`,
`environment/dashfood/seed.json` (the world) and `tests/expected.json` (what the
verifier expects of it).

## Limits

- The agent is root in the task container, where the app and its store also live.
  The journal check stops shortcuts such as writing to the database; it is not a
  security boundary against an agent that sets out to forge the app's state. Read
  the transcript when a pass looks too easy.
- The image has no browser. An agent uses the pages over HTTP or the JSON API; a
  browser-driving agent needs one added to the image.
- Two tasks are a prototype, not a suite. The percentages above mean little until
  there are enough tasks, and each has been run enough times, to see a real drop.
