# silvasonic-analysis

> **Status:** partial. The skeleton exists; no worker runs on it yet. The bat worker moves onto it next, BirdNET after that.

The loop every analysis worker shares, written once (architecture review R2, 2026-12-06). Only analysis workers import it.

## AS-IS

An analyzer subclasses `AnalysisWorker` ([`worker.py`](src/silvasonic/analysis/worker.py)) and decides what is its own:

| Hook | What the analyzer decides |
| --- | --- |
| `ready_model` | Open and check its model, retrying or holding unhealthy as the model needs; `None` ends the loop without a claim |
| `candidates` | Extra conditions a recording must meet to be claimed (the bat worker: 384 kHz) |
| `audio_path` | Where a recording's audio lies |
| `analyse` | One recording, into an `AnalysisOutcome`: its `done` entry and its detections |
| `on_ready`, `before_claim`, `newest_first`, `model_key`, `before_finish`, `after_finish` | Optional: start-up work, housekeeping per round, claim order, the model stored when a recording is given up, what is stored before the result, counting and handing on after it |

The loop owns:

- **The claim** (Worker Pull, ADR-0037): one recording at a time, through `silvasonic.core.database.pull`.
- **Giving up.** After `MAX_ATTEMPTS` takeovers the recording is not analysed once more.
- **A missing file.** Before the analysis starts.
- **Storing.** The result, or the entry of a recording that is not analysed, always under the claim. A claim lost meanwhile drops the result.
- **An orderly stop.** The claim goes back uncounted, shielded from the cancellation.
- **Database errors.** A soft fail (ADR-0030): health reports `database_unavailable`, and the claim runs out.

Its log events carry the analyzer's name as their prefix (`bats.claim_lost`).

### What becomes of a recording that is not analysed

[`policy.py`](src/silvasonic/analysis/policy.py) decides this for every analyzer, and nothing else does. `give_up` says when to stop trying, `classify` turns an error raised by the analysis into a fault, and `state_for` turns a fault into the entry the recording ends with:

| Fault | Raised by | Entry |
| --- | --- | --- |
| `ATTEMPTS_EXHAUSTED` | The attempt after `MAX_ATTEMPTS` | `failed`, `attempts_exhausted`, with the model that gave up |
| `FILE_MISSING` | No file before the analysis | `failed`, `file_missing` |
| `FILE_VANISHED` | The file is gone after the analysis failed | `failed`, `file_missing` |
| `FILE_UNREADABLE` | `AudioUnreadableError`: 0 bytes, no header, no audio | `failed`, `error` |
| `SAMPLE_RATE_UNSUPPORTED` | `UnsupportedSampleRateError` | `skipped`, `sample_rate_unsupported` |
| `ANALYSIS_ERROR` | Any other error of the analysis | `failed`, `error` |

An error of the database or a lost claim is never a fault of the recording; it goes to the loop. A rule about giving up or about a file that cannot be read changes in this module.

`WorkerEnvSettings` ([`settings.py`](src/silvasonic/analysis/settings.py)) is the environment every worker shares; each worker adds its own fields.

## TO-BE

- The bat worker on the skeleton, then BirdNET.
- With BirdNET, the helpers both workers write twice move here: model registration with retry, clips, species rows, statistics, settings loading.
- The species enrichment moves from `core` after that (architecture review R2, step 5).
