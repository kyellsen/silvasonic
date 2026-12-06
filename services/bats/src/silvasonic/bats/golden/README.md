# Golden values of the bat worker

| File | What |
| --- | --- |
| `pipistrellus_pipistrellus_xc1195920_1100ms.flac` | The first 1.1 s of xeno-canto XC1195920 (*Pipistrellus pipistrellus*, Philippe Grange, CC0), 384 kHz, the samples unchanged |
| `golden_bsgbat_r1.json` | What the authors' code produces for that excerpt: the segment of `data384.py` (librosa), the logits of checkpoint r1 in PyTorch and in ONNX; and the trigger levels of the worker as a regression value |

Written by `prototypes/bat-model-check/make_golden.py` from the catalogue entries
`ZENODO/BSGBAT`, `HUGGINGFACE/BSGBAT_ONNX` and `XENOCANTO/BAT_REFERENCES`.
The expected values never come from the code under test, except
`trigger_levels_db`: the original has no trigger.

They lie in the package, not among the tests, because the worker reads them
at every start: its self-test (`silvasonic.bats.selftest`) runs the excerpt
through spectrogram and model and refuses to claim a recording when the
result misses these values. The two files are 350 KB.

`tests/unit/test_golden.py` checks the front end and the trigger against
them in every run. `tests/integration/test_golden_model.py` checks the model
and the whole analysis; it needs the ONNX file, which is not in the
repository, and is skipped unless `SILVASONIC_BATS_TEST_MODEL_DIR` names a
directory holding `bsgbat_v0.21_r1.onnx`.
