# Restore classic mode

- Base 20dd98db. Supersedes 06565a9f per coordinator scope.
- Confirmed switch records native identity on the finite owner. Extras use within.
- Standalone reuses its live lease. DailyOrchestrator releases each lease before extras, so final daily cleanup acquires once without reclaiming focus after reconciliation.
- put_back consumes the record before attempting input. Calls without a journal only notify if a record remains.
- Fresh PlayerInput for cleanup only. Restore interruption log in finally, keep the task F10 latch for shutdown.
- No player_input or stop_outcome changes. Child sessions only notify.
- Real task entry simulations compare normal outcomes and failures to disabled cleanup. No live game test. Check highlighted classic row and return from settings on Windows.
