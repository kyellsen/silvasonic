# Test fixtures of the bat worker

Short excerpts of real recordings for the activity trigger's tests
(`tests/unit/test_trigger.py`). All are 384 kHz FLAC, 16-bit mono, cut from
the first sample of their source with `soundfile`. The samples of the
xeno-canto excerpt are unchanged; the two room excerpts are high-pass
filtered (below).

| File | Source | What it shows |
| --- | --- | --- |
| `quiet_room_pulse_train_2000ms.flac` | A 10 s Raw recording of the first station (UltraMic 384 EVO) in a quiet room, 2026-12-05, evening; first 2 s, high-pass filtered | Pulses of 2 to 6 ms at 37 kHz, 100 per second, from electronics near the microphone. The model called them *Pipistrellus kuhlii*. Over the plain noise floor its windows reach 22.5 to 24.8 dB, all above the threshold of 16 dB in force then. Now the strongest reaches 19.3 dB |
| `quiet_room_idle_1500ms.flac` | A 10 s Raw recording of the same station and room, 2026-12-05, later that evening; first 1.5 s, high-pass filtered | The room with a weaker train at 36 kHz. Over the plain floor its windows reach 16.8 and 17.3 dB, also above 16 dB. Now they reach 13.8 and 15.0 dB |
| `rhinolophus_ferrumequinum_xc1195934_1100ms.flac` | xeno-canto XC1195934, Philippe Grange, CC0-1.0, first 1.1 s; catalogue entry `XENOCANTO/BAT_REFERENCES` | Constant-frequency calls of a greater horseshoe bat at 81 kHz, present most of the time. The trigger must keep them active (34.7 dB) |

## The room excerpts hold ultrasound only

The two room recordings were made in a house, so only their ultrasound is
in the repository. Each excerpt was filtered whole, in double precision:
gain 1 from 10 kHz up, 0 below 8 kHz, a raised-cosine ramp between
(−6 dB at 9 kHz). The pass band starts at 10 kHz, just above the
trigger's default band edge of 9 kHz; from 9 to 10 kHz the excerpts lost
1.4 to 1.8 dB. Tool: NumPy, then rounding to 16 bits, written with
`soundfile`:

```python
x = samples_int16 / 32768.0
f = np.fft.rfftfreq(len(x), 1 / 384_000)
gain = 0.5 - 0.5 * np.cos(np.pi * np.clip((f - 8_000) / 2_000, 0, 1))
y = np.fft.irfft(np.fft.rfft(x) * gain, len(x))
samples_int16 = np.round(y * 32768).clip(-32768, 32767).astype(np.int16)
```

What is left from 20 Hz to 8 kHz, as the mean square of that band's part
(full scale 1.0):

| Excerpt | Before | After | Attenuation |
| --- | --- | --- | --- |
| `quiet_room_pulse_train_2000ms.flac` | −55.4 dBFS | −114.9 dBFS | 59.5 dB |
| `quiet_room_idle_1500ms.flac` | −60.4 dBFS | −115.0 dBFS | 54.6 dB |

The remainder is the noise of rounding to 16 bits (−114.9 dBFS expected in
that band), not the recording: the filter's gain there is zero, and the
remainder's correlation with the band before is below 0.01. Above 10 kHz
the samples differ by that rounding alone (−101 dBFS). The trigger's window
levels, over either floor, moved by at most 0.01 dB.

## Origin

The two room recordings are the station operator's own recordings,
published here under the repository's licence (file `LICENCE`, at the
repository's root). They are in no dataset catalogue entry; where the full
recordings are kept for good is not settled yet. Their date and station are
their provenance; the checksums below identify the source files.

| File | SHA-256 |
| --- | --- |
| `quiet_room_pulse_train_2000ms.flac` | `7af1ce3524471a49baf21a8d082dc8a0fde30a58b4a5e49791922dc30a85f92a` |
| `quiet_room_idle_1500ms.flac` | `629e30370404cc4c3b73632d8c207121427c7ad4171df1da2d3da3840db6c150` |
| `rhinolophus_ferrumequinum_xc1195934_1100ms.flac` | `49ca8024b96c231331a5fef32c87748bba7bef24c819f6ceb24ec9da3c25ef60` |

| Source of | SHA-256 of the source |
| --- | --- |
| `quiet_room_pulse_train_2000ms.flac` | `82e730481981daa51cf3ceee1138a2cd6483b825053003b5bbb724ef1c36f7c0` |
| `quiet_room_idle_1500ms.flac` | `65a24e8594d10e40d7cd0ea72a1559398107e69ad5d2dac3a60e52878eca2043` |
| `rhinolophus_ferrumequinum_xc1195934_1100ms.flac` (`XC1195934.wav`) | `cb7b6c022416e377942d681ab6723655b479d075c7d8ae7910b3a4d2e5432052` |

The pipistrelle excerpt of the golden values
(`src/silvasonic/bats/golden/`) is the fourth real recording the trigger is
tested on (`tests/unit/test_golden.py`).
