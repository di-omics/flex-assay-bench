# Flex assay bench

Di Hu

Opentrons Flex protocols, a seeded per-well simulator, a digital twin and a benchmark for one
question: given a plate map, camera footage, robot logs and reader data, is an unexpected dose
response genuine or a handling error, and which single extra experiment would tell you?

The assays are GPCR functional readouts (IP-One, cAMP Gs and Gi, beta-arrestin). The first real
run is a filmed dyed-water serial dilution, so the simulator is checked against the robot before
any biology.

## Status

- All 10 protocols pass `opentrons_simulate` (opentrons 10.1.0). None has run on a robot yet.
- For all 10, the commands the Opentrons engine produces (`opentrons analyze`) match the
  simulator's strokes one for one, also with heights raised 1.5 mm (`engine-check`, run in CI).
  The twin replays 8 of them (all but the 2 cAMP 384-well protocols).
- The simulator, the benchmark cases and the camera are simulated. Water results and biology
  results are kept apart.
- Model runs (Claude Opus 5.5 and Astra 6.2) are wired in but have not been run.
- 655 tests (`python -m pytest`); `-m "not slow"` skips the simulator checks.

## Quick start

```
python3.12 -m venv .venv
.venv/bin/pip install -e ".[test]"
.venv/bin/python -m flexbench milestone
```

`milestone` is the one-command check: it renders the dye protocol and runs `opentrons_simulate`
on it, simulates the run with one missed transfer (seed 2026: nozzle 8 misses the carry from
column 10 to column 9), lets the dye check find the changed wells (H5 to H10, F1 1.0), scores the
built-in policies on 16 simulated IP-One cases and writes `out/report.html`.

## Commands

| Command | What it does |
|---|---|
| `python -m flexbench milestone` | dye protocol, one missed transfer, scored report |
| `python -m flexbench render-all` | write every protocol to `protocols/` and simulate each |
| `python -m flexbench plan ip1` | one plan: deck, loads, volumes, checks |
| `python -m flexbench bench` | held-out cases, every policy, plus any `--model name=command` |
| `python -m flexbench ingest` | after the real dye run: run log and plate values vs the plan |
| `python -m flexbench.reader_packet --help` | join measured IP-One, cAMP or β-arrestin channels to the archived assay plan |
| `python -m flexbench robot ...` | Flex HTTP API: status, runs, watch, pull; gated upload and start |
| `python -m flexbench twin` | export the digital twin's data to `twin/data/` |
| `python -m flexbench engine-check` | every protocol through the Opentrons engine vs what the twin replays |
| `python -m flexbench.benchsheet` | the bench sheet for the dye run, `bench/thursday_dye_run.html` |
| `python -m flexbench.photo` | top-down plate photo to a Well,value CSV |
| `python -m flexbench.plr_flex` | run a plan through PyLabRobot (untested on hardware) |
| `python -m flexbench.claude_policy` | a Claude model as a benchmark policy |
| `python -m flexbench.openai_policy` | an OpenAI model (Astra 6.2) as a benchmark policy |
| `python -m flexbench.bench_report OUT` | the results page of a bench run, `OUT/bench/results.html` |

## Assays

For physical follow-up, see [the dye profile cross-check, assay controls and reader intake](bench/assay_transfer.md). A separate model comparison uses its own frozen dye protocol.

| Assay | Receptor | Cells | Reference | Kit and manual | Readout |
|---|---|---|---|---|---|
| IP-One | muscarinic M1 (CHRM1), Gq | CHO-K1, human M1 | carbachol | Revvity IP-One Gq 62IPAPEB/C/J, manual v11, Oct 2025 | HTRF 665/620 |
| cAMP Gs | beta2-adrenergic (ADRB2), Gs | HEK293 | isoproterenol | Revvity cAMP Gs Dynamic 62AM4PEB/C/J, manual v11, Oct 2025 | HTRF 665/620 |
| cAMP Gi | muscarinic M2 (CHRM2), Gi | CHO-K1, human M2 | carbachol, forskolin-raised cAMP | Revvity cAMP Gi 62AM9PEB/C/J, manual v7, Oct 2025 | HTRF 665/620 |
| beta-arrestin | beta2-adrenergic (ADRB2) | PathHunter eXpress ADRB2 | isoproterenol | Eurofins DiscoverX PathHunter eXpress, manual 70-255 rev 6 | luminescence |
| dyed water | none | none | dye stock | none | camera colour, absorbance if a reader is free |

Kit facts come from the manuals above (`flexbench/vendor.py`); each kit also lists what the manual
does not say. Results are reported as EC50 and Emax relative to the reference agonist. HTRF ratios
are 665/620 x 10^4, turned into IP1 or cAMP with the kit's standard curve.

Each plan does compound prep and an 11-point serial dilution first, then the assay. The checks
cover dilution math, pipette range, dead volume, overfilling during the run and off-deck steps.

## Benchmark

Cases come in 4 matched pairs of kinds, each a genuine response and a handling error that look
alike: `genuine_partial` / `fault_prep`, `genuine_low_potency` / `fault_serial`, `clean` /
`fault_well`, `genuine_glare` / `fault_partial_well`. A policy sees a packet (plate map, per-well
camera volumes, robot log summary, reader data); the hidden cause stays apart for scoring. Model
commands are not sent the case ID, whose last digit is the index of the hidden kind.

Scores per case: the fault call (right or wrong), localization (F1 of the suspect wells), the
choice of one extra experiment, and curve recovery after its exclusions and extra well (EC50 and
Emax within tolerance of the truth). Overall is the mean of call, next experiment and recovery.
An answer without a valid call scores 0 on every metric.

Held-out set: 4 assays x seeds 101 to 104 x 8 kinds = 128 cases.

| Policy | Overall | Notes |
|---|---|---|
| oracle | 1.0 | reads the hidden cause: the ceiling |
| baseline | 0.844 | rules over the packet; right on 6 of the 8 kinds |
| naive | 0.621 | always "genuine": no exclusions, extends the top of the curve |

The 2 kinds the rules get wrong (`genuine_glare`, `fault_partial_well`) are where models have room.

Any model plugs in as a command that reads a packet as JSON on stdin and prints one decision as
JSON on its last line of stdout:

```
python -m flexbench bench --model "opus-5.5=python -m flexbench.claude_policy"
```

`claude_policy` calls the Anthropic Messages API (`claude-opus-5-5` by default) with only the
standard library and needs `ANTHROPIC_API_KEY`; `--dry-run` sends nothing. `openai_policy` does
the same through the OpenAI Responses API (`gpt-6.2-astra` by default) and needs
`OPENAI_API_KEY`. Both send the same system prompt, packet text, JSON schema, reasoning effort
(high) and output cap (16,000 tokens), and both replies go through the same validator. The system
prompt goes to Astra as a developer message ahead of the packet, so both models read it first
(`--top-level-instructions` sends it as top-level instructions, which GPT-6.2 reads after the
input). Each row records the model version that answered, latency, tokens and cost. Cost is
priced from the token counts each API reports, at list prices: the OpenAI API discounts repeated
prompt prefixes by itself, while the Claude adapter sends no `cache_control`, so every Claude call
is billed at the full input price (with `--repeats`, cost per case is not like for like).

A model command prints a decision (a JSON object with a `call`) for every reply its model gives
(call `invalid` when the reply is unusable). When its model gave no reply, it prints nothing,
exits with an error without printing a decision, or prints a decision with `"no_answer": true`
(as the repo adapters do), so `--retry-invalid` can ask again. A model that can read files or
run code (an agent) must run without access to this repo or the `--out` folder:
`OUT/bench/rows.jsonl` holds the oracle's answers and the kind of every case, and the held-out
cases can be rebuilt from the public code and seeds.

A full comparison, priced first:

```
python -m flexbench bench --estimate --repeats 3 \
  --model "opus-5.5=python -m flexbench.claude_policy" \
  --model "astra-6.2=python -m flexbench.openai_policy"
python -m flexbench bench --out out/run1 --repeats 3 --jobs 4 --max-cost 100 \
  --model "opus-5.5=python -m flexbench.claude_policy" \
  --model "astra-6.2=python -m flexbench.openai_policy"
python -m flexbench.bench_report out/run1
```

- `--estimate` prints requests, input tokens and dollars per model, then exits; it sends nothing.
- A run stops before any call when a command runs `python -m flexbench.claude_policy` or
  `python -m flexbench.openai_policy` without `--dry-run` and its key (`ANTHROPIC_API_KEY` or
  `OPENAI_API_KEY`) is not set, or holds a character an HTTP header cannot carry (a line break, a
  space, a tab or another control character inside it, or a non-ASCII character such as a curly
  quote; white space around it is trimmed, as the adapters trim it): every answer would be
  invalid. With `--resume`, only a model that still has calls to make needs its key. Only a
  command whose first word is the python program (or the Windows launcher `py`) is checked; one
  that starts with another word (`env`, `op run`, `uv run`, `caffeinate`) is not, as a wrapper
  may set the key out of the bench's sight. The message names the variable only.
- `--repeats K` asks each model every case K times. Model answers vary from run to run, so the
  results page shows each repeat and the spread between them.
- `--jobs N` runs N model calls at once. `--max-cost USD` starts no new call once the finished
  ones cost that much; calls already running finish, so a run can pass the cap by up to N calls.
- Every answer is written to `OUT/bench/rows.jsonl` as it arrives, with a hash of the packet it
  answered. `--resume` goes on from that file without asking again, unless the packet a row
  answered has changed: that call is asked again and its old row moves aside, as below. Resume in
  the Python environment the run started in: another numpy or scipy can change the fitted numbers
  in a packet, and resume then asks those calls again (within `--max-cost`).
- `--resume --retry-invalid` also asks again the calls that got no answer from the model (a dry
  run, a missing key, an API or network error, a timeout, a command that could not start, printed
  nothing, or exited with an error without printing a decision); their old rows move to
  `rows.replaced-DATE-TIME.jsonl`. A call the cost cap keeps from being asked again keeps its old
  row. A run stopped first (Ctrl-C, `kill -9`) leaves `rows.pending`, which names that file:
  leave it there. The next run on that `--out` puts back the old rows of the calls with no new
  answer yet, as if they had never moved, and `bench_report` counts them meanwhile. A model's own
  invalid answer (not JSON, the wrong shape, a refusal, cut off at the output cap) stands, also
  when a command that exited 0 prints it as is: asking again would give that model extra tries.
  Rows written before `--retry-invalid` existed carry no `no_answer` mark, so it never asks them
  again: delete those lines to ask again. At the end the run writes `scores.jsonl` and
  `summary.json`.
- A run holds `OUT/bench/run.lock` until it ends, so a second run on the same `--out` stops
  before any call: give every run its own `--out`. The lock goes with its process, even after
  `kill -9`, and the next run takes over the file; on Windows, delete a killed run's `run.lock`
  by hand.
- `milestone` writes its own bench files to `out/milestone_bench/`, apart from `out/bench/`;
  `python -m flexbench.bench_report out/milestone_bench` shows them.
- `bench_report` writes `OUT/bench/results.html`: each policy's scores, per assay and per pair of
  kinds, with invalid answers, latency, tokens and cost.

## Digital twin

`twin/index.html` replays 8 of the 10 protocols (all but the 2 cAMP 384-well ones) on a 3D Flex,
with a top-camera plate view. The robot's shapes, colours and finishes are matched by eye to
Opentrons' product photos, not measured. Each
protocol has a clean run and runs with one missed transfer; the dye check marks what it flags,
and "Show what happened" reveals the hidden fault. Data: `python -m flexbench twin`. To view it
locally: `python -m http.server -d twin 8000`, then open `http://localhost:8000/#dye_plate`.

`python -m flexbench engine-check` runs each protocol file through the Opentrons protocol engine
(`opentrons analyze`, the engine the Flex runs) and lines its commands up with the simulator's
events, which the twin replays. It checks every tip pickup and drop; every aspirate and dispense
(labware, well, volume, flow rate, height above the well bottom, push-out); every mix (well,
volume, cycles); every pause; and the order of the step comments. It runs each file again with
"Raise heights (mm)" at 1.5 and checks that every height rises by exactly that much. It also reads
the engine's commands as a run log, to check that `ingest` splits them into the plan's steps. This
shows the twin replays what the robot will be sent. It says nothing about how the liquid behaves,
or where the labware really sits; the dyed-water run checks those.

## The 100 µL dyed-water protocol

A separate model comparison uses its own [80 µL protocol, plate map and scorer](https://github.com/di-omics/ot-flex-automation/tree/c1eecdef59a88e8f8a40e557164a02babb1c1d5a/bench). The commands below are for this repository's 100 µL plate.

11-point 2-fold dilution of blue food dye in water, 8 replicate rows, a water blank in column 12,
100 uL per well. Run 1 dilutes in the 96-well plate (`protocols/dye_96_p1000.py`, about 8 min);
Run 2 dilutes in a deep-well plate and stamps 100 uL into a read plate
(`protocols/dye_96_p1000_deepwell.py`, about 11.5 min). A hand-made standard (8 levels made
directly from the same stock) turns plate values into dye fractions.

What is compared with the plan: timing per step (from the run log), well identity and the
dilution per step (from a plate reader or a top-down photo).

```
python -m flexbench robot pull --host ROBOT_IP --run RUN_ID
python -m flexbench.photo photo.jpg --a1 X,Y --a12 X,Y --h1 X,Y --h12 X,Y --std-a1 X,Y --std-h1 X,Y --overlay overlay.bmp
python -m flexbench ingest --run-log out/runs/RUN_ID.json --plate plate.csv --standard standard.csv --layout plate
```

`photo` takes the pixel centres of the corner wells (and of the STD column beside the plate) and writes
`plate.csv` and `standard.csv`; check the overlay before trusting the numbers. `ingest` reads Well,value
CSVs and plate-reader grids (a 1..12 header and one row per plate row).

## Driving the robot

- Run protocols from the Opentrons App with Labware Position Check. Every protocol has a
  "Raise heights (mm)" setting (0 to 3 mm, default 0) for stand-in plates whose wells are
  shallower than the labware definition; the bench sheet's well-depth check says when to use it.
- `robot status`, `runs`, `watch` and `pull` only read (GET requests). `upload` needs
  `--mode practice|real`. `start` also needs `--go` and labware offsets copied from a run where
  Labware Position Check was done; it never retries. `stop` needs `--go`.
- `plr_flex` runs the same steps through PyLabRobot. It needs `--host`, `--mode` and `--go`, is
  untested on hardware and, at the PyLabRobot version read, can run only the dye plate layout.

## Layout

```
flexbench/     plans, protocol renderer, simulator, cases, policies, scoring, report, twin export,
               engine check, robot API helper, PyLabRobot runner, photo reader, bench sheet,
               Claude and OpenAI policies, results page
protocols/     the rendered Flex protocols (Python API 2.20) and manifest.json
twin/          the digital twin page and its data
bench/         the bench sheet for the dyed-water run
tests/         pytest suite
out/           generated reports and run logs (not tracked)
```

## Limits

- Nothing here has run on a robot or a real plate yet; the dyed-water run is the first check.
- The simulator's noise, fault and camera models are assumptions to be fitted to that run.
- The robot helper was checked against the robot-server source (8.8.2 and 10.1.0), not a robot.
- Labware stand-ins: the plates on hand run under the Corning and NEST definitions; check well
  depth before the first run.
