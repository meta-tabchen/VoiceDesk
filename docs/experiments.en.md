# Choosing a transcription and speaker workflow

**English** · [简体中文](experiments.md) · [Home](../README.md)

| Task | Starting point | Trade-off |
| --- | --- | --- |
| Transcribe on CPU | Qwen3-ASR 1.7B + ForcedAligner | Separate transcription, alignment and speaker segmentation make it easier to isolate errors. Long recordings can be slow. |
| Label turns on compatible NVIDIA hardware | MOSS Transcribe Diarize | Generates text, timestamps and speaker labels together. Review overlapping speech and the ends of clips. Requires BF16. |
| Find a recurring voice | Enroll a reference with consent, then inspect candidates in a separate recording | Numbers are local to a recording. Matching numbers alone cannot establish identity. |
| Maintain a larger archive | Opt into automatic enrollment | CAMPPlus and ReDimNet2+ compare speech across recordings after quality checks for overlap, clipping and weak audio. |

## Reproducible synthetic speech check

Two different Chinese passages of about 13 seconds each, synthesized using the same Windows voice. Enroll the first clip and retrieve a candidate in the second.

| Path | Text similarity A | Text similarity B | Cross-clip speaker cosine |
| --- | ---: | ---: | ---: |
| Qwen 1.7B | 0.978 | 1.000 | 0.9728 |
| MOSS | 0.978 | 1.000 | 0.9716 |

Text similarity uses Python’s `SequenceMatcher.ratio()` after normalization. It does not measure character error rate. The last column comes from the speaker suggestion endpoint and can vary with segmentation. These two clips check integration only. They cannot rank the models or test overlap and false matches on unfamiliar speakers.

With models installed and a compatible Windows voice available, choose one command.

```powershell
# CPU
.\.venv\Scripts\python.exe -B tests/manual_speech.py --cpu
# Compare both paths on supported NVIDIA hardware
.\.venv\Scripts\python.exe -B tests/manual_speech.py --moss
```

[Script and assertions](../tests/manual_speech.py) · [Model sources](models.md)

## Private evaluation of seven scoring features

Short utterances can lack evidence, while whole groups can mix voices. An experimental pipeline used one W2V-BERT 2.0 + MHFA encoder with seven related features (`direct`, `trim`, `guarded`, `global`, `pooled`, `best`, `local`). They combine segment, context and group evidence. The scores share an encoder and cannot be treated as independent votes.

**This research setup requires a separate runtime, reference gallery and calibration. These figures do not measure the standard installation.**

| Evaluation | Judged examples | Precision | Recall |
| --- | ---: | ---: | ---: |
| Focused review after a second listening pass | 1,291 | 91.61% | 88.53% |
| Random archive sample with a fixed gallery | 3,038 of 7,885 | 90.38% | 76.61% |

Manual corrections were hidden in the focused review. Of 1,180 predictions, 1,081 were correct. Of 1,221 eligible utterances, 99 received a wrong name and 41 were missed. Another 1,144 were unresolved and excluded. The random sample includes only examples where two reviews agreed. Different populations prevent attributing the difference to any single feature.

For your own evaluation, separate enrollment and test recordings, include unfamiliar speakers and report unresolved cases alongside precision and recall. Count false names as well as missed names. Keep manual corrections and anonymous labels available.

## Automatic sync

[Simulated tests](../tests/test_auto_sync.py) cover discovery, limited permissions, new snapshots, interrupted downloads, duplicate jobs and triggering processing after disconnect. Physical pairing and network-specific discovery still need field testing.

Only synthetic examples, methods and aggregates are published. No private recordings, transcripts, identity mappings or embeddings are included.

## Idle GPU check

After launch and before your first transcription, run this in PowerShell. Expect an unloaded model and zero CUDA modules in the workspace server. This measures the server process only. Other programs and desktop rendering can still consume GPU memory.

```powershell
$serverId = (Get-NetTCPConnection -LocalPort 18765 -State Listen).OwningProcess
(Invoke-RestMethod http://127.0.0.1:18765/api/status).moss_loaded
@((Get-Process -Id $serverId).Modules | Where-Object ModuleName -Match 'torch|nvcuda|cudart|cublas|cudnn').Count
```
