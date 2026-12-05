# bat-model-check

> **Status:** prototype · scripts of the BSG-BAT model check for milestone v0.15.0, Phase 1

**AS-IS:** Five scripts that answer what the bat worker (`services/bats`) relies on:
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

`frontend.py` holds the front end and the activity trigger as the worker has
them (`silvasonic.bats.spectrogram`, `silvasonic.bats.trigger`); a change in
one belongs in the other. `original.py` loads the authors' `data384.py` and
`supervised.py` by path, and only if their SHA-256 is the one recorded there.
`model.py` opens the ONNX sessions.

```bash
uv sync
uv run python check_frontend.py --original-code <dir> --out results/frontend.json <wav>...
uv run python check_onnx.py --original-code <dir> --pt-dir <dir> --onnx-dir <dir> --out results/onnx.json <wav>...
uv run python evaluate.py --onnx-dir <dir> --refs refs.json --refs-dir <dir> --out results/evaluate.json
uv run python measure.py --onnx-dir <dir> --out results/measure.json
```
