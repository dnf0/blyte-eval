Repo rules (blyte-eval):
- NEVER start a benchmark or paid run: no scripts/paired_run.py, run_canary.sh, or any command that calls a model API or launches task containers. Tests use stub binaries only.
- Do NOT prune or remove Docker containers, images, or volumes (no `make clean-docker`, no `docker system prune`).
- Do NOT edit historical data under results/.
- Use `uv run` for Python. Respect `UV_FROZEN=1` and do not change dependencies without updating `uv.lock`.
- Before committing, run: `make lint && make test`. Report the results.
