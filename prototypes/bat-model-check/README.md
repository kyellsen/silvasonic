# bat-model-check

> **Status:** prototype · scripts of the BSG-BAT model check for milestone v0.15.0, Phase 1

**AS-IS:** Scripts that answer what the bat worker (`services/bats`) relies on:
whether the ONNX files give the results of the authors' PyTorch checkpoints,
whether a NumPy front end gives the spectrogram of the authors' librosa code,
how one checkpoint compares with the ensemble of six, and what each costs.
The findings are in
[`docs/development/research/bsg_bat_check_2026_12.md`](../../docs/development/research/bsg_bat_check_2026_12.md).

The folder is a project of its own (`uv sync` here installs librosa and
PyTorch, which the station never needs) and is not a member of the workspace.
Model files, the authors' code and the reference recordings are not in the
repository; every script takes their directories as arguments.

| Script | Question | Needs |
| --- | --- | --- |
| `check_frontend.py` | Does `frontend.py` (NumPy) give the segments of the original `data384.py` (librosa)? | the authors' code, recordings |
| `check_onnx.py` | Do the six ONNX files give the logits of the six PyTorch checkpoints? | the authors' code, `.pt` and `.onnx` files, recordings |
| `evaluate.py` | Which species does each checkpoint, and the ensemble, report for recordings of known species? What does the activity trigger drop, at which threshold and from which band edge? | `.onnx` files, recordings, `refs.json` |
| `measure.py` | Time per window, real-time factor and peak memory: front end alone, one checkpoint, six | `.onnx` files |
| `check_examples.py` | Does the worker itself (`silvasonic.bats`) give the logits the authors published for their three examples? Runs in the repository's environment | the Zenodo archive, `bsgbat_v0.21_r1.onnx` |
| `make_golden.py` | Writes the worker's golden values (`services/bats/src/silvasonic/bats/golden/`) from the original code | the authors' code, `model_v0.21_r1.pt`, `.onnx` file, XC1195920 |

`frontend.py` holds the front end and the activity trigger as the worker has
them (`silvasonic.bats.spectrogram`, `silvasonic.bats.trigger`); a change in
one belongs in the other. `original.py` loads the authors' `data384.py` and
`supervised.py` by path, and only if their SHA-256 is the one recorded there.
`model.py` opens the ONNX sessions.

```bash
uv sync
uv run python check_frontend.py --original-code <dir> --out results/frontend.json <wav>...
uv run python check_onnx.py --original-code <dir> --pt-dir <dir> --onnx-dir <dir> --out results/onnx.json <wav>...
uv run python evaluate.py --onnx-dir <dir> --refs refs.json --refs-dir <dir> --out /var/tmp/silvasonic-bat-model-check/evaluation.json --summary results/evaluation_summary.json
uv run python measure.py --onnx-dir <dir> --out results/measure.json
uv run --project ../.. python check_examples.py <zenodo dir> <onnx dir> results/examples.json
uv run python make_golden.py --original-code <dir> --pt-dir <dir> --onnx-dir <dir> --recording <XC1195920.wav> --out ../../services/bats/src/silvasonic/bats/golden
```

The inputs are catalogue entries of `~/code/infra/datasets`: `ZENODO/BSGBAT`
(the authors' archive with code, checkpoints and examples; unpack it into a
workspace), `HUGGINGFACE/BSGBAT_ONNX` (the ONNX files) and the reference
recordings `XENOCANTO/BAT_REFERENCES` and `INATURALIST/BAT_REFERENCES`.
`refs.json` names the recordings relative to `~/datasets`, so `--refs-dir ~/datasets`.
`results/` holds the run of 2026-12-05 on the workstation. Of the evaluation
it holds the totals only (`evaluation_summary.json`); the values of each
recording are not kept in the repository, their table is in the report.
