# TASK_28b4 — Observe cold and warm late-film preview cost

Prerequisite: TASK_28b3. Scope: one diagnostic run and progress evidence;
no product changes. Stop for reviewer after committing.

## Procedure

Reuse the actual render/preview API and existing audio_ranges fixture
helpers, or a small one-off scratch script (no new tracked diagnostic
framework). Generate one 90-minute mono AAC or AC3 source with
distinguishable, varying synthetic signal using FFmpeg and the existing
sample-rate conventions. No long picture encode; use a tiny black
picture and one long audio clip retimed by 25/24 or 24/25.
Use the actual preview render path with a disposable prepared store,
not a second renderer. Request one short early range, one late cold
range and a distinct nearby warm range; request the warm interval
once with preparation disabled as the identical exact reference.
Use an exact float PCM preset for comparing decoded samples. Give the
uncached reference a fresh composition-preview destination/cache so it
actually renders, rather than hitting the already composed preview.
One invocation of each case, not a codec/rate matrix or repeated timings.

Record cold/warm wall time, actual preparation count, stored PCM bytes,
and actual input arguments for warm read. The proven seekable raw PCM
offset plus absence of original audio processing establishes the
bounded warm graph; do not build a /proc sampler or add decoder
instrumentation. Record any separate tail verification reads as such.
Check cancelled/early requests were covered in 28b2/3; don't rerun them.
Report cold cost honestly: a first late miss may prepare the whole
clip once; warm latency does not prove the cold case is interactive.

## Acceptance

- Early and cold/warm late requests actually complete on the ordinary
  long clip. Warm result equals the independent reference in decoded
  sample count and values and reads only prepared PCM. Early miss
  stays direct. One complete prepared entry is reused, with bytes
  within configured budget and owned paths released on close.
- Report actual measured times and budget on the machine used. If a
  normal case is refused, preparation/reuse fails, or fidelity differs,
  BLOCKED. If the cold time is unacceptable for the intended workflow,
  report that evidence for reviewer decision; do not disguise it as a
  successful warm result or invent a new algorithm here.

Run the single diagnostic procedure and lint changed Python if any.
Document commands/fixture and compact table in progress; stop for
review before TASK_28c. No full suite or new diagnostic library.
