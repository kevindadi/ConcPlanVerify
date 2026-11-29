# Parallel Batch Phase Barrier

Build a two-stage parallel batch processing coordinator in Rust for two compute worker threads:

- Each worker independently computes its assigned partition summary during Stage 1 and records that it has reached the phase boundary.
- Neither worker may begin Stage 2 cross-partition aggregation until both workers have finished Stage 1.
- Workers synchronize between Stage 1 and Stage 2 via coordinated wave handoff or dedicated peer completion signals so neither worker proceeds before both Stage 1 partitions finish and zero signals are misrouted or lost.
- Shared batch metadata tracks Stage 1 completions, Stage 2 completions, and aggregated summary totals so every batch completes cleanly and counts remain consistent.
