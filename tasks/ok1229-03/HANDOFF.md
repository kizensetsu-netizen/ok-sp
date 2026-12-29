# Recording skips

- Base 4151ba35. Only herd recording consults skipped areas. Existing route identity and atomic replacement are reused.
- A round-specific F10 flag distinguishes keyboard stops from combat or clicking stop. Check held state before writing.
- Simulations in test_herd and test_herd_routes cover selection, unrecognised landings, reset, persistence and 3 m boundary.
- Windows still needs a real short press and held F10 check from a rooftop, plus an indoor landing. No live operation performed.
