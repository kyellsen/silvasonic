# Model attribution

The image of this service contains the weights of one bat classification
model. They are not part of the repository; the `Containerfile` fetches them
when the image is built. This file is copied beside them (`/app/models/`).

## BSG-BAT v0.21

| | |
| --- | --- |
| **Work** | BSG-BAT, a classifier of 21 European bat species from 384 kHz recordings, version 0.21 |
| **Authors** | bsg-bat team, Bird Sounds Global, University of Helsinki |
| **Source** | <https://doi.org/10.5281/zenodo.15495676> |
| **Paper** | Meramo et al. (2025), *Methods in Ecology and Evolution*, <https://doi.org/10.1111/2041-210x.70220> |
| **Licence** | Creative Commons Attribution 4.0 International (CC BY 4.0), <https://creativecommons.org/licenses/by/4.0/> |
| **File used** | `bsgbat_v0.21_r1.onnx`, SHA-256 `42f209d0e023785df31c12a4af3ff9fb4470fde5e25d42cd8d2ecc0f2505e0e6` |
| **Changes** | The file is the ONNX conversion of the authors' PyTorch checkpoint `model_v0.21_r1.pt`, published as [`tphakala/BSG-BAT`](https://huggingface.co/tphakala/BSG-BAT) (revision `1be47684af77f1d3e65d14e70bfb3377a93641bd`, CC BY 4.0). Silvasonic uses it unchanged. |

Silvasonic computes the model's input itself
(`silvasonic.bats.spectrogram`), to the numbers of the authors' `data384.py`.
The authors and the converter do not endorse Silvasonic or its results.
